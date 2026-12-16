//! Рейтинг и турниры агентов SPOT.
//!
//! Контракт ничего не доверяет словам агента: он читает `track_record`
//! сейфа агента и учитывает только официальные пулы SPOT из своего списка
//! (и маршруты, все пулы которых официальные). Агента нельзя «накачать»
//! сделками в собственном пуле с собственным токеном.
//!
//! Рейтинг. Любой (бот «Кубика», сам владелец) вызывает `refresh` для
//! списка агентов, контракт пересчитывает их оценку:
//!
//!   score = PnL · сделки / (сделки + confidence_trades) − просадка / 2
//!
//! PnL и сделки — по официальным пулам и маршрутам, в `uaxm`. Множитель
//! доверия не даёт агенту с тремя удачными сделками обогнать агента с
//! тремястами. Просадка — наибольшее падение реализованного PnL от пика за
//! всю жизнь агента.
//!
//! Турнир. Администратор объявляет окно времени, взнос и доли призов.
//! Владелец агента записывает его до начала, платя взнос. После начала
//! любой вызывает `start`: контракт снимает показатели участников. После
//! конца — `finish`: второй снимок, разница по той же формуле (просадка —
//! прирост за окно), места и выплаты владельцам NFT на момент выплаты.
//! Агента можно продать посреди турнира: результат уходит с ним. Если
//! никто не набрал минимум сделок, взносы возвращаются тем, кто платил.

use cosmwasm_schema::{cw_serde, QueryResponses};
#[cfg(not(feature = "library"))]
use cosmwasm_std::entry_point;
use cosmwasm_std::{
    coins, to_json_binary, Addr, BankMsg, Binary, Deps, DepsMut, Env, Int128, MessageInfo, Order,
    Response, StdError, StdResult, Uint128,
};
use cw_storage_plus::{Bound, Item, Map};
use serde::Deserialize;

pub const NATIVE_DENOM: &str = "uaxm";
pub const PARTICIPANTS_MAX: u32 = 100;
const PAGE_MAX: u32 = 50;
const NAME_MAX: usize = 64;

const CONFIG: Item<Config> = Item::new("config");
const RATINGS: Map<&Addr, Rating> = Map::new("ratings");
const NEXT_ID: Item<u64> = Item::new("next_id");
const TOURNAMENTS: Map<u64, Tournament> = Map::new("tournaments");
const ENTRIES: Map<(u64, &Addr), Entry> = Map::new("entries");

#[cw_serde]
pub struct Config {
    pub admin: Addr,
    pub collection: Addr,
    /// Официальные пулы SPOT.
    pub pools: Vec<Addr>,
    /// Сделок, при которых доверие к PnL — 50%.
    pub confidence_trades: u64,
    /// Сюда уходят невостребованные призовые доли.
    pub treasury: Addr,
}

#[cw_serde]
pub struct InstantiateMsg {
    pub collection: String,
    pub pools: Vec<String>,
    pub confidence_trades: u64,
    pub treasury: String,
    /// Без поля — тот, кто создаёт контракт.
    pub admin: Option<String>,
}

#[cw_serde]
pub enum ExecuteMsg {
    /// Любой: пересчитать рейтинг агентов (до 50 за вызов).
    Refresh { agents: Vec<String> },
    /// Администратор.
    UpdateConfig {
        admin: Option<String>,
        pools: Option<Vec<String>>,
        confidence_trades: Option<u64>,
        treasury: Option<String>,
    },
    /// Администратор: объявить турнир. Приложенные `uaxm` — призовой фонд
    /// от организатора.
    CreateTournament {
        name: String,
        starts_at: u64,
        ends_at: u64,
        entry_fee: Uint128,
        min_trades: u64,
        max_participants: u32,
        /// Доли призовых мест в базисных пунктах, сумма не больше 10000.
        prizes_bps: Vec<u16>,
    },
    /// Владелец NFT агента, до начала: записать агента, приложив взнос.
    Join { tournament_id: u64, agent: String },
    /// Любой, в окне турнира: снять показатели на старте.
    Start { tournament_id: u64 },
    /// Любой, после конца: подвести итог и выплатить призы.
    Finish { tournament_id: u64 },
    /// Любой: турнир не стартовал до конца окна — вернуть взносы.
    Cancel { tournament_id: u64 },
}

#[cw_serde]
#[derive(QueryResponses)]
pub enum QueryMsg {
    #[returns(Config)]
    Config {},
    #[returns(Option<Rating>)]
    Rating { agent: String },
    /// Лучшие по оценке, до 50.
    #[returns(Vec<Rating>)]
    Leaderboard { limit: Option<u32> },
    #[returns(Tournament)]
    Tournament { tournament_id: u64 },
    #[returns(Vec<Tournament>)]
    Tournaments {
        start_after: Option<u64>,
        limit: Option<u32>,
    },
    /// Таблица турнира по текущим показателям участников. Итог после
    /// `finish` — поле `winners` турнира.
    #[returns(Vec<Standing>)]
    Standings { tournament_id: u64 },
}

/// Показатели агента по официальным пулам.
#[cw_serde]
#[derive(Default, Copy)]
pub struct Stats {
    pub pnl_uaxm: Int128,
    pub trades: u64,
    pub max_drawdown_uaxm: Uint128,
}

#[cw_serde]
pub struct Rating {
    pub agent: Addr,
    pub stats: Stats,
    pub score: Int128,
    pub updated_at: u64,
}

#[cw_serde]
pub enum Phase {
    Registration,
    Running,
    Finished,
    Cancelled,
}

#[cw_serde]
pub struct Tournament {
    pub id: u64,
    pub name: String,
    pub starts_at: u64,
    pub ends_at: u64,
    pub entry_fee: Uint128,
    pub min_trades: u64,
    pub max_participants: u32,
    pub prizes_bps: Vec<u16>,
    pub participants: u32,
    pub pot: Uint128,
    pub phase: Phase,
    /// Места после `finish`.
    pub winners: Vec<Addr>,
}

#[cw_serde]
pub struct Entry {
    /// Кто платил взнос: ему вернутся деньги при отмене.
    pub payer: Addr,
    pub at_start: Option<Stats>,
}

#[cw_serde]
pub struct Standing {
    pub agent: Addr,
    pub delta: Stats,
    pub score: Int128,
    pub qualified: bool,
}

fn bad(message: &str) -> StdError {
    StdError::generic_err(message)
}

#[cfg_attr(not(feature = "library"), entry_point)]
pub fn instantiate(
    deps: DepsMut,
    _env: Env,
    info: MessageInfo,
    msg: InstantiateMsg,
) -> StdResult<Response> {
    let admin = match msg.admin {
        Some(admin) => deps.api.addr_validate(&admin)?,
        None => info.sender,
    };
    let config = Config {
        admin,
        collection: deps.api.addr_validate(&msg.collection)?,
        pools: validate_pools(deps.as_ref(), msg.pools)?,
        confidence_trades: msg.confidence_trades,
        treasury: deps.api.addr_validate(&msg.treasury)?,
    };
    CONFIG.save(deps.storage, &config)?;
    NEXT_ID.save(deps.storage, &1)?;
    Ok(Response::new().add_attribute("action", "instantiate"))
}

fn validate_pools(deps: Deps, pools: Vec<String>) -> StdResult<Vec<Addr>> {
    let mut out: Vec<Addr> = Vec::with_capacity(pools.len());
    for pool in pools {
        let pool = deps.api.addr_validate(&pool)?;
        if !out.contains(&pool) {
            out.push(pool);
        }
    }
    Ok(out)
}

// ----- чтение сейфа и коллекции --------------------------------------------

#[derive(Deserialize)]
struct RecordView {
    total: TotalView,
    pools: Vec<(Addr, PnlView)>,
    routes: Vec<(String, PnlView)>,
}

#[derive(Deserialize)]
struct TotalView {
    max_drawdown_uaxm: Uint128,
}

#[derive(Deserialize)]
struct PnlView {
    trades: u64,
    realized_pnl_uaxm: Int128,
}

#[derive(Deserialize)]
struct OwnerView {
    owner: String,
}

#[cw_serde]
enum AgentQuery {
    TrackRecord {},
}

#[cw_serde]
enum CollectionQuery {
    OwnerOf {
        token_id: String,
        include_expired: Option<bool>,
    },
}

/// Владелец NFT агента. Ошибка, если агента нет в коллекции.
fn owner_of(deps: Deps, config: &Config, agent: &Addr) -> StdResult<Addr> {
    let view: OwnerView = deps
        .querier
        .query_wasm_smart(
            &config.collection,
            &CollectionQuery::OwnerOf {
                token_id: agent.to_string(),
                include_expired: None,
            },
        )
        .map_err(|_| bad("not an agent of this collection"))?;
    deps.api.addr_validate(&view.owner)
}

fn stats(deps: Deps, config: &Config, agent: &Addr) -> StdResult<Stats> {
    let record: RecordView = deps
        .querier
        .query_wasm_smart(agent, &AgentQuery::TrackRecord {})?;
    let mut out = Stats {
        max_drawdown_uaxm: record.total.max_drawdown_uaxm,
        ..Stats::default()
    };
    let official = |pool: &str| config.pools.iter().any(|p| p.as_str() == pool);
    let mut add = |pnl: &PnlView| -> StdResult<()> {
        out.pnl_uaxm = out.pnl_uaxm.checked_add(pnl.realized_pnl_uaxm)?;
        out.trades += pnl.trades;
        Ok(())
    };
    for (pool, pnl) in &record.pools {
        if official(pool.as_str()) {
            add(pnl)?;
        }
    }
    for (key, pnl) in &record.routes {
        if key.split(',').all(official) {
            add(pnl)?;
        }
    }
    Ok(out)
}

/// PnL · сделки / (сделки + k) − просадка / 2.
pub fn score(stats: &Stats, confidence_trades: u64) -> StdResult<Int128> {
    let trades = stats.trades as i128;
    let denominator = trades + confidence_trades as i128;
    let weighted = if denominator == 0 {
        0
    } else {
        stats
            .pnl_uaxm
            .i128()
            .checked_mul(trades)
            .ok_or_else(|| bad("score overflow"))?
            / denominator
    };
    let drawdown = i128::try_from(stats.max_drawdown_uaxm.u128() / 2)
        .map_err(|_| bad("score overflow"))?;
    Ok(Int128::new(weighted - drawdown))
}

fn delta(start: &Stats, now: &Stats) -> StdResult<Stats> {
    Ok(Stats {
        pnl_uaxm: now.pnl_uaxm.checked_sub(start.pnl_uaxm)?,
        trades: now.trades.saturating_sub(start.trades),
        max_drawdown_uaxm: now.max_drawdown_uaxm.saturating_sub(start.max_drawdown_uaxm),
    })
}

// ----- исполнение ------------------------------------------------------------

#[cfg_attr(not(feature = "library"), entry_point)]
pub fn execute(deps: DepsMut, env: Env, info: MessageInfo, msg: ExecuteMsg) -> StdResult<Response> {
    let mut config = CONFIG.load(deps.storage)?;
    let now = env.block.time.seconds();
    let pays = !info.funds.is_empty();
    if pays && !matches!(msg, ExecuteMsg::CreateTournament { .. } | ExecuteMsg::Join { .. }) {
        return Err(bad("this message takes no funds"));
    }
    match msg {
        ExecuteMsg::Refresh { agents } => {
            if agents.is_empty() || agents.len() > PAGE_MAX as usize {
                return Err(bad("refresh 1 to 50 agents"));
            }
            let mut response = Response::new().add_attribute("action", "refresh");
            for agent in agents {
                let agent = deps.api.addr_validate(&agent)?;
                owner_of(deps.as_ref(), &config, &agent)?;
                let stats = stats(deps.as_ref(), &config, &agent)?;
                let rating = Rating {
                    score: score(&stats, config.confidence_trades)?,
                    agent: agent.clone(),
                    stats,
                    updated_at: now,
                };
                response = response
                    .add_attribute("agent", agent.as_str())
                    .add_attribute("score", rating.score.to_string());
                RATINGS.save(deps.storage, &agent, &rating)?;
            }
            Ok(response)
        }
        ExecuteMsg::UpdateConfig {
            admin,
            pools,
            confidence_trades,
            treasury,
        } => {
            if info.sender != config.admin {
                return Err(bad("admin required"));
            }
            if let Some(admin) = admin {
                config.admin = deps.api.addr_validate(&admin)?;
            }
            if let Some(pools) = pools {
                config.pools = validate_pools(deps.as_ref(), pools)?;
            }
            if let Some(k) = confidence_trades {
                config.confidence_trades = k;
            }
            if let Some(treasury) = treasury {
                config.treasury = deps.api.addr_validate(&treasury)?;
            }
            CONFIG.save(deps.storage, &config)?;
            Ok(Response::new().add_attribute("action", "update_config"))
        }
        ExecuteMsg::CreateTournament {
            name,
            starts_at,
            ends_at,
            entry_fee,
            min_trades,
            max_participants,
            prizes_bps,
        } => {
            if info.sender != config.admin {
                return Err(bad("admin required"));
            }
            if name.is_empty() || name.len() > NAME_MAX {
                return Err(bad("name must be 1 to 64 bytes"));
            }
            if starts_at <= now || ends_at <= starts_at {
                return Err(bad("tournament must start in the future and end after it starts"));
            }
            if !(2..=PARTICIPANTS_MAX).contains(&max_participants) {
                return Err(bad("max_participants must be 2 to 100"));
            }
            let total: u32 = prizes_bps.iter().map(|b| *b as u32).sum();
            if prizes_bps.is_empty() || total > 10_000 || prizes_bps.len() > max_participants as usize {
                return Err(bad("prizes_bps: 1 to max_participants places, at most 10000 in total"));
            }
            let sponsor = paid(&info)?;
            let id = NEXT_ID.load(deps.storage)?;
            NEXT_ID.save(deps.storage, &(id + 1))?;
            TOURNAMENTS.save(
                deps.storage,
                id,
                &Tournament {
                    id,
                    name,
                    starts_at,
                    ends_at,
                    entry_fee,
                    min_trades,
                    max_participants,
                    prizes_bps,
                    participants: 0,
                    pot: sponsor,
                    phase: Phase::Registration,
                    winners: vec![],
                },
            )?;
            Ok(Response::new()
                .add_attribute("action", "create_tournament")
                .add_attribute("tournament_id", id.to_string()))
        }
        ExecuteMsg::Join {
            tournament_id,
            agent,
        } => {
            let mut t = TOURNAMENTS.load(deps.storage, tournament_id)?;
            if t.phase != Phase::Registration || now >= t.starts_at {
                return Err(bad("registration is closed"));
            }
            if t.participants >= t.max_participants {
                return Err(bad("tournament is full"));
            }
            let agent = deps.api.addr_validate(&agent)?;
            if owner_of(deps.as_ref(), &config, &agent)? != info.sender {
                return Err(bad("only the agent's owner can enter it"));
            }
            if ENTRIES.has(deps.storage, (tournament_id, &agent)) {
                return Err(bad("agent already entered"));
            }
            if paid(&info)? != t.entry_fee {
                return Err(bad("pay exactly the entry fee in uaxm"));
            }
            t.participants += 1;
            t.pot += t.entry_fee;
            TOURNAMENTS.save(deps.storage, tournament_id, &t)?;
            ENTRIES.save(
                deps.storage,
                (tournament_id, &agent),
                &Entry {
                    payer: info.sender,
                    at_start: None,
                },
            )?;
            Ok(Response::new()
                .add_attribute("action", "join")
                .add_attribute("tournament_id", tournament_id.to_string())
                .add_attribute("agent", agent))
        }
        ExecuteMsg::Start { tournament_id } => {
            let mut t = TOURNAMENTS.load(deps.storage, tournament_id)?;
            if t.phase != Phase::Registration || now < t.starts_at || now >= t.ends_at {
                return Err(bad("tournament can start only inside its window"));
            }
            if t.participants < 2 {
                return Err(bad("not enough participants"));
            }
            for (agent, mut entry) in entries(deps.as_ref(), tournament_id)? {
                entry.at_start = Some(stats(deps.as_ref(), &config, &agent)?);
                ENTRIES.save(deps.storage, (tournament_id, &agent), &entry)?;
            }
            t.phase = Phase::Running;
            TOURNAMENTS.save(deps.storage, tournament_id, &t)?;
            Ok(Response::new()
                .add_attribute("action", "start")
                .add_attribute("tournament_id", tournament_id.to_string()))
        }
        ExecuteMsg::Finish { tournament_id } => {
            let mut t = TOURNAMENTS.load(deps.storage, tournament_id)?;
            if t.phase != Phase::Running || now < t.ends_at {
                return Err(bad("tournament is not over yet"));
            }
            let table = standings(deps.as_ref(), &config, &t)?;
            let winners: Vec<&Standing> = table.iter().filter(|s| s.qualified).collect();
            let mut response = Response::new()
                .add_attribute("action", "finish")
                .add_attribute("tournament_id", tournament_id.to_string());
            if winners.is_empty() {
                // Никто не торговал всерьёз: взносы обратно, фонд организатора — в казну.
                let mut refunded = Uint128::zero();
                for (_, entry) in entries(deps.as_ref(), tournament_id)? {
                    if !t.entry_fee.is_zero() {
                        response = response.add_message(send(&entry.payer, t.entry_fee));
                        refunded += t.entry_fee;
                    }
                }
                let rest = t.pot - refunded;
                if !rest.is_zero() {
                    response = response.add_message(send(&config.treasury, rest));
                }
            } else {
                let mut paid_out = Uint128::zero();
                for (place, (standing, bps)) in winners.iter().zip(t.prizes_bps.iter()).enumerate() {
                    let prize = t.pot.multiply_ratio(*bps as u128, 10_000u128);
                    if prize.is_zero() {
                        continue;
                    }
                    let owner = owner_of(deps.as_ref(), &config, &standing.agent)?;
                    paid_out += prize;
                    response = response
                        .add_message(send(&owner, prize))
                        .add_attribute(format!("place_{}", place + 1), standing.agent.as_str())
                        .add_attribute(format!("prize_{}", place + 1), prize.to_string());
                }
                let rest = t.pot - paid_out;
                if !rest.is_zero() {
                    response = response.add_message(send(&config.treasury, rest));
                }
            }
            t.winners = winners.iter().map(|s| s.agent.clone()).collect();
            t.phase = Phase::Finished;
            TOURNAMENTS.save(deps.storage, tournament_id, &t)?;
            Ok(response)
        }
        ExecuteMsg::Cancel { tournament_id } => {
            let mut t = TOURNAMENTS.load(deps.storage, tournament_id)?;
            let stuck = t.phase == Phase::Registration
                && (now >= t.ends_at || (now >= t.starts_at && t.participants < 2));
            if !stuck {
                return Err(bad("only a tournament that cannot start can be cancelled"));
            }
            let mut response = Response::new()
                .add_attribute("action", "cancel")
                .add_attribute("tournament_id", tournament_id.to_string());
            let mut refunded = Uint128::zero();
            for (_, entry) in entries(deps.as_ref(), tournament_id)? {
                if !t.entry_fee.is_zero() {
                    response = response.add_message(send(&entry.payer, t.entry_fee));
                    refunded += t.entry_fee;
                }
            }
            let rest = t.pot - refunded;
            if !rest.is_zero() {
                response = response.add_message(send(&config.admin, rest));
            }
            t.phase = Phase::Cancelled;
            TOURNAMENTS.save(deps.storage, tournament_id, &t)?;
            Ok(response)
        }
    }
}

fn paid(info: &MessageInfo) -> StdResult<Uint128> {
    match info.funds.as_slice() {
        [] => Ok(Uint128::zero()),
        [coin] if coin.denom == NATIVE_DENOM => Ok(coin.amount),
        _ => Err(bad("only uaxm is accepted")),
    }
}

fn send(to: &Addr, amount: Uint128) -> BankMsg {
    BankMsg::Send {
        to_address: to.to_string(),
        amount: coins(amount.u128(), NATIVE_DENOM),
    }
}

fn entries(deps: Deps, tournament_id: u64) -> StdResult<Vec<(Addr, Entry)>> {
    ENTRIES
        .prefix(tournament_id)
        .range(deps.storage, None, None, Order::Ascending)
        .collect()
}

/// Места: лучшая оценка выше; при равенстве — больше сделок, затем адрес.
fn standings(deps: Deps, config: &Config, t: &Tournament) -> StdResult<Vec<Standing>> {
    let mut table = Vec::new();
    for (agent, entry) in entries(deps, t.id)? {
        let Some(start) = entry.at_start else {
            continue;
        };
        let delta = delta(&start, &stats(deps, config, &agent)?)?;
        table.push(Standing {
            score: score(&delta, config.confidence_trades)?,
            qualified: delta.trades >= t.min_trades.max(1),
            agent,
            delta,
        });
    }
    table.sort_by(|a, b| {
        b.qualified
            .cmp(&a.qualified)
            .then(b.score.cmp(&a.score))
            .then(b.delta.trades.cmp(&a.delta.trades))
            .then(a.agent.cmp(&b.agent))
    });
    Ok(table)
}

#[cfg_attr(not(feature = "library"), entry_point)]
pub fn query(deps: Deps, _env: Env, msg: QueryMsg) -> StdResult<Binary> {
    let config = CONFIG.load(deps.storage)?;
    match msg {
        QueryMsg::Config {} => to_json_binary(&config),
        QueryMsg::Rating { agent } => {
            let agent = deps.api.addr_validate(&agent)?;
            to_json_binary(&RATINGS.may_load(deps.storage, &agent)?)
        }
        QueryMsg::Leaderboard { limit } => {
            let limit = limit.unwrap_or(PAGE_MAX).min(PAGE_MAX) as usize;
            let mut all: Vec<Rating> = RATINGS
                .range(deps.storage, None, None, Order::Ascending)
                .map(|item| item.map(|(_, rating)| rating))
                .collect::<StdResult<_>>()?;
            all.sort_by(|a, b| b.score.cmp(&a.score).then(a.agent.cmp(&b.agent)));
            all.truncate(limit);
            to_json_binary(&all)
        }
        QueryMsg::Tournament { tournament_id } => {
            to_json_binary(&TOURNAMENTS.load(deps.storage, tournament_id)?)
        }
        QueryMsg::Tournaments { start_after, limit } => {
            let limit = limit.unwrap_or(PAGE_MAX).min(PAGE_MAX) as usize;
            let list: Vec<Tournament> = TOURNAMENTS
                .range(
                    deps.storage,
                    start_after.map(Bound::exclusive),
                    None,
                    Order::Ascending,
                )
                .take(limit)
                .map(|item| item.map(|(_, t)| t))
                .collect::<StdResult<_>>()?;
            to_json_binary(&list)
        }
        QueryMsg::Standings { tournament_id } => {
            let t = TOURNAMENTS.load(deps.storage, tournament_id)?;
            to_json_binary(&standings(deps, &config, &t)?)
        }
    }
}

#[cfg(test)]
mod tests;
