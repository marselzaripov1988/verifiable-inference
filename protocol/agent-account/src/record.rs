//! Послужной список агента: опыт, который переходит вместе с NFT.
//!
//! Цифры не сообщает рантайм, их считает сам сейф. Перед каждым торговым
//! действием (своп, заявка, исполнение, отмена) он запоминает свои
//! балансы двух активов пары, а после действия (`reply`) сравнивает их.
//! Разница и есть то, что агент отдал и получил. Подделать её рантаймом
//! нельзя: монеты либо пришли в сейф, либо нет.
//!
//! Из этого по каждому пулу копятся:
//!
//! - число сделок и оборот;
//! - позиция в токене пары и её себестоимость в `uaxm` (средняя цена);
//! - реализованный PnL в `uaxm`, его пик и наибольшая просадка от пика;
//! - прибыльные и убыточные продажи.
//!
//! PnL считается только для пар с `uaxm`, а продажа токена, купленного
//! не этим агентом (пополнение со стороны), прибыли не добавляет: в счёт
//! идёт лишь та часть, что агент сам купил. Статистика лежит по пулам,
//! чтобы рейтинг и турниры могли учитывать только официальные пулы SPOT:
//! в своём пуле владелец мог бы «наторговать» себе прибыль.
//!
//! Лимитная заявка — одна на пул (как у рантайма): при исполнении или
//! отмене вложенное в неё сопоставляется с полученным без номера заявки.

use cosmwasm_schema::cw_serde;
use cosmwasm_std::{
    Addr, Deps, DepsMut, Env, Int128, Order, Reply, Response, StdError, StdResult, SubMsgResult,
    Uint128,
};
use cw_storage_plus::{Item, Map};

use crate::trade::{Asset, Pair};

pub const TRADE_REPLY: u64 = 1;
const DENOM: &str = crate::DENOM;

/// Какое действие ждёт ответа и балансы до него.
const PENDING: Item<Pending> = Item::new("record_pending");
const POOLS: Map<&Addr, PoolRecord> = Map::new("record_pools");
const TOTAL: Item<Totals> = Item::new("record_total");
/// Маршруты: ключ — адреса пулов через запятую, в порядке шагов.
const ROUTES: Map<&str, RouteRecord> = Map::new("record_routes");

#[cw_serde]
#[derive(Copy)]
pub enum Action {
    Swap,
    PlaceOrder,
    /// Исполнение или отмена заявки: обе закрывают открытую заявку пула.
    CloseOrder,
}

#[cw_serde]
struct Pending {
    pool: Addr,
    pair: Pair,
    action: Action,
    before1: Uint128,
    before2: Uint128,
}

/// Открытая заявка пула: что в неё вложено.
#[cw_serde]
pub struct OpenOrder {
    pub asset: Asset,
    pub amount: Uint128,
    pub placed_at: u64,
}

#[cw_serde]
#[derive(Default)]
pub struct PoolRecord {
    /// Сделки: своп или исполненная (хотя бы частично) заявка.
    pub trades: u64,
    /// Оборот в `uaxm` (для пар с `uaxm`): отданное плюс полученное.
    pub volume_uaxm: Uint128,
    /// Токен пары, купленный агентом и ещё не проданный.
    pub position: Uint128,
    /// Себестоимость этой позиции в `uaxm`.
    pub cost_uaxm: Uint128,
    pub realized_pnl_uaxm: Int128,
    pub wins: u64,
    pub losses: u64,
    pub open_order: Option<OpenOrder>,
    pub first_trade_at: Option<u64>,
    pub last_trade_at: Option<u64>,
}

#[cw_serde]
#[derive(Default)]
pub struct Totals {
    pub trades: u64,
    pub volume_uaxm: Uint128,
    pub realized_pnl_uaxm: Int128,
    /// Пик реализованного PnL и наибольшее падение от пика.
    pub peak_pnl_uaxm: Int128,
    pub max_drawdown_uaxm: Uint128,
    pub wins: u64,
    pub losses: u64,
    pub first_trade_at: Option<u64>,
    pub last_trade_at: Option<u64>,
}

/// Маршруты считаются отдельно от пулов: рейтинг засчитывает маршрут,
/// только если все его пулы официальные. PnL — для маршрутов по кругу
/// из `uaxm` в `uaxm` (арбитраж): получено минус отдано.
#[cw_serde]
#[derive(Default)]
pub struct RouteRecord {
    pub trades: u64,
    pub volume_uaxm: Uint128,
    pub realized_pnl_uaxm: Int128,
    pub wins: u64,
    pub losses: u64,
    pub last_trade_at: Option<u64>,
}

#[cw_serde]
pub struct TrackRecord {
    pub total: Totals,
    pub pools: Vec<(Addr, PoolRecord)>,
    pub routes: Vec<(String, RouteRecord)>,
}

fn bad(message: &str) -> StdError {
    StdError::generic_err(message)
}

#[cw_serde]
enum Cw20Query {
    Balance { address: String },
}

#[derive(serde::Deserialize)]
struct Cw20Balance {
    balance: Uint128,
}

pub(crate) fn balance(deps: Deps, env: &Env, asset: &Asset) -> StdResult<Uint128> {
    Ok(match asset {
        Asset::Native(denom) => {
            deps.querier
                .query_balance(&env.contract.address, denom)?
                .amount
        }
        Asset::Cw20(token) => {
            let res: Cw20Balance = deps.querier.query_wasm_smart(
                token,
                &Cw20Query::Balance {
                    address: env.contract.address.to_string(),
                },
            )?;
            res.balance
        }
    })
}

/// Перед торговым действием: одна заявка на пул и снимок балансов.
pub fn before(
    deps: DepsMut,
    env: &Env,
    pool: &Addr,
    pair: &Pair,
    action: Action,
) -> StdResult<()> {
    let record = POOLS.may_load(deps.storage, pool)?.unwrap_or_default();
    match action {
        Action::PlaceOrder if record.open_order.is_some() => {
            return Err(bad("pool already has an open order"))
        }
        Action::CloseOrder if record.open_order.is_none() => {
            return Err(bad("pool has no open order"))
        }
        _ => {}
    }
    let pending = Pending {
        pool: pool.clone(),
        pair: pair.clone(),
        action,
        before1: balance(deps.as_ref(), env, &pair.token1)?,
        before2: balance(deps.as_ref(), env, &pair.token2)?,
    };
    PENDING.save(deps.storage, &pending)
}

/// Изменение баланса: (ушло, пришло).
fn delta(before: Uint128, after: Uint128) -> (Uint128, Uint128) {
    if after >= before {
        (Uint128::zero(), after - before)
    } else {
        (before - after, Uint128::zero())
    }
}

/// Сделка: отдал `give` актива `give_asset`, получил `get` актива `get_asset`.
struct Fill<'a> {
    give_asset: &'a Asset,
    give: Uint128,
    get_asset: &'a Asset,
    get: Uint128,
}

fn is_axm(asset: &Asset) -> bool {
    matches!(asset, Asset::Native(denom) if denom == DENOM)
}

fn signed(value: Uint128) -> StdResult<Int128> {
    Int128::try_from(value).map_err(|_| bad("amount too large"))
}

/// Учесть сделку в записи пула. Возвращает изменение реализованного PnL.
fn apply_fill(record: &mut PoolRecord, fill: &Fill, now: u64) -> StdResult<Option<Int128>> {
    record.trades += 1;
    record.first_trade_at.get_or_insert(now);
    record.last_trade_at = Some(now);
    if is_axm(fill.give_asset) && !is_axm(fill.get_asset) {
        // Покупка токена за uaxm.
        record.volume_uaxm = record.volume_uaxm.checked_add(fill.give)?;
        record.position = record.position.checked_add(fill.get)?;
        record.cost_uaxm = record.cost_uaxm.checked_add(fill.give)?;
        return Ok(None);
    }
    if is_axm(fill.get_asset) && !is_axm(fill.give_asset) {
        // Продажа токена за uaxm. В счёт идёт только купленное агентом.
        record.volume_uaxm = record.volume_uaxm.checked_add(fill.get)?;
        if record.position.is_zero() || fill.give.is_zero() {
            return Ok(None);
        }
        let sold = fill.give.min(record.position);
        let cost = record.cost_uaxm.multiply_ratio(sold, record.position);
        let proceeds = fill.get.multiply_ratio(sold, fill.give);
        record.position -= sold;
        record.cost_uaxm -= cost;
        let pnl = signed(proceeds)?.checked_sub(signed(cost)?)?;
        record.realized_pnl_uaxm = record.realized_pnl_uaxm.checked_add(pnl)?;
        if pnl > Int128::zero() {
            record.wins += 1;
        } else if pnl < Int128::zero() {
            record.losses += 1;
        }
        return Ok(Some(pnl));
    }
    // Пара без uaxm: только число сделок.
    Ok(None)
}

pub fn reply(deps: DepsMut, env: Env, reply: Reply) -> StdResult<Response> {
    if reply.id != TRADE_REPLY {
        return Err(bad("unknown reply"));
    }
    if let SubMsgResult::Err(err) = reply.result {
        return Err(bad(&err));
    }
    let pending = PENDING.load(deps.storage)?;
    PENDING.remove(deps.storage);
    let pair = &pending.pair;
    let (out1, in1) = delta(pending.before1, balance(deps.as_ref(), &env, &pair.token1)?);
    let (out2, in2) = delta(pending.before2, balance(deps.as_ref(), &env, &pair.token2)?);
    let now = env.block.time.seconds();
    let mut record = POOLS
        .may_load(deps.storage, &pending.pool)?
        .unwrap_or_default();

    let fill = match pending.action {
        Action::Swap => {
            if !out1.is_zero() && !in2.is_zero() {
                Some(Fill { give_asset: &pair.token1, give: out1, get_asset: &pair.token2, get: in2 })
            } else if !out2.is_zero() && !in1.is_zero() {
                Some(Fill { give_asset: &pair.token2, give: out2, get_asset: &pair.token1, get: in1 })
            } else {
                None
            }
        }
        Action::PlaceOrder => {
            let (asset, amount) = if !out1.is_zero() {
                (pair.token1.clone(), out1)
            } else {
                (pair.token2.clone(), out2)
            };
            record.open_order = Some(OpenOrder { asset, amount, placed_at: now });
            None
        }
        Action::CloseOrder => {
            let order = record
                .open_order
                .take()
                .ok_or_else(|| bad("pool has no open order"))?;
            let (refund, received, get_asset) = if order.asset == pair.token1 {
                (in1, in2, &pair.token2)
            } else {
                (in2, in1, &pair.token1)
            };
            let consumed = order.amount.saturating_sub(refund);
            if consumed.is_zero() || received.is_zero() {
                None
            } else {
                let give_asset = if order.asset == pair.token1 { &pair.token1 } else { &pair.token2 };
                Some(Fill { give_asset, give: consumed, get_asset, get: received })
            }
        }
    };

    let mut response = Response::new();
    if let Some(fill) = fill {
        let pnl = apply_fill(&mut record, &fill, now)?;
        add_to_total(deps.storage, &fill, pnl, now)?;
        if let Some(pnl) = pnl {
            response = response.add_attribute("realized_pnl", pnl.to_string());
        }
        response = response
            .add_attribute("action", "trade_recorded")
            .add_attribute("gave", fill.give)
            .add_attribute("got", fill.get);
    }
    POOLS.save(deps.storage, &pending.pool, &record)?;
    Ok(response)
}

fn volume(fill: &Fill) -> Uint128 {
    if is_axm(fill.give_asset) {
        fill.give
    } else if is_axm(fill.get_asset) {
        fill.get
    } else {
        Uint128::zero()
    }
}

fn add_to_total(
    storage: &mut dyn cosmwasm_std::Storage,
    fill: &Fill,
    pnl: Option<Int128>,
    now: u64,
) -> StdResult<()> {
    let mut total = TOTAL.may_load(storage)?.unwrap_or_default();
    total.trades += 1;
    total.first_trade_at.get_or_insert(now);
    total.last_trade_at = Some(now);
    total.volume_uaxm = total.volume_uaxm.checked_add(volume(fill))?;
    if let Some(pnl) = pnl {
        total.realized_pnl_uaxm = total.realized_pnl_uaxm.checked_add(pnl)?;
        if pnl > Int128::zero() {
            total.wins += 1;
        } else if pnl < Int128::zero() {
            total.losses += 1;
        }
        if total.realized_pnl_uaxm > total.peak_pnl_uaxm {
            total.peak_pnl_uaxm = total.realized_pnl_uaxm;
        }
        let drop = total
            .peak_pnl_uaxm
            .checked_sub(total.realized_pnl_uaxm)?
            .unsigned_abs();
        if drop > total.max_drawdown_uaxm {
            total.max_drawdown_uaxm = drop;
        }
    }
    TOTAL.save(storage, &total)
}

/// Учесть исполненный маршрут. Возвращает атрибуты для события.
pub(crate) fn record_route(
    deps: DepsMut,
    now: u64,
    pools: &[&Addr],
    give_asset: &Asset,
    give: Uint128,
    get_asset: &Asset,
    get: Uint128,
) -> StdResult<Vec<(String, String)>> {
    let key = pools
        .iter()
        .map(|pool| pool.as_str())
        .collect::<Vec<_>>()
        .join(",");
    let fill = Fill {
        give_asset,
        give,
        get_asset,
        get,
    };
    let mut route = ROUTES.may_load(deps.storage, &key)?.unwrap_or_default();
    route.trades += 1;
    route.last_trade_at = Some(now);
    route.volume_uaxm = route.volume_uaxm.checked_add(volume(&fill))?;
    let pnl = if is_axm(give_asset) && is_axm(get_asset) {
        let pnl = signed(get)?.checked_sub(signed(give)?)?;
        route.realized_pnl_uaxm = route.realized_pnl_uaxm.checked_add(pnl)?;
        if pnl > Int128::zero() {
            route.wins += 1;
        } else if pnl < Int128::zero() {
            route.losses += 1;
        }
        Some(pnl)
    } else {
        None
    };
    ROUTES.save(deps.storage, &key, &route)?;
    add_to_total(deps.storage, &fill, pnl, now)?;
    let mut attrs = vec![
        ("action".to_string(), "route_recorded".to_string()),
        ("gave".to_string(), give.to_string()),
        ("got".to_string(), get.to_string()),
    ];
    if let Some(pnl) = pnl {
        attrs.push(("realized_pnl".to_string(), pnl.to_string()));
    }
    Ok(attrs)
}

pub fn query(deps: Deps) -> StdResult<TrackRecord> {
    Ok(TrackRecord {
        total: TOTAL.may_load(deps.storage)?.unwrap_or_default(),
        pools: POOLS
            .range(deps.storage, None, None, Order::Ascending)
            .collect::<StdResult<Vec<_>>>()?,
        routes: ROUTES
            .range(deps.storage, None, None, Order::Ascending)
            .collect::<StdResult<Vec<_>>>()?,
    })
}

pub fn forget_order(deps: DepsMut, pool: &Addr) -> StdResult<()> {
    let mut record = POOLS.may_load(deps.storage, pool)?.unwrap_or_default();
    if record.open_order.take().is_none() {
        return Err(bad("pool has no open order"));
    }
    POOLS.save(deps.storage, pool, &record)
}
