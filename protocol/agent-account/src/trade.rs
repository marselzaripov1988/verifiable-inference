//! Торговля из сейфа агента в SPOT AXIOME.
//!
//! Схема из ответа SPOT 7 декабря 2026: рантайм → этот контракт → AMM-пул
//! (`swap`) или контракт заявок SPOT (`place_native`, `execute`, `cancel`).
//! SPOT не проверяет NFT и не ограничивает вызывающего: владелец заявки —
//! адрес, создавший её, то есть этот сейф. Поэтому все ограничения здесь:
//!
//! - торговать можно только в парах из белого списка владельца;
//! - у каждого актива предел на сделку и суточный предел (UTC);
//! - `min_output` обязателен и ненулевой: своп без защиты от
//!   проскальзывания рабочему ключу запрещён;
//! - выход свопа и возврат заявки приходят на этот же адрес, вывести
//!   средства наружу рабочий ключ не может.
//!
//! Маршрут (`route`) — 2–4 свопа подряд в одной транзакции, из актива в
//! тот же актив: круг арбитража AXM → A → B → C → AXM. Пул маршрута либо в
//! белом списке, либо создан из кода, который владелец разрешил для
//! маршрутов (`set_route_codes`, код AMM-пула SPOT): тогда токены пула
//! контракт берёт из самого пула (и запоминает: токены пула SPOT не
//! меняются), и агент сам выбирает активы и путь. Код пула сверяется при
//! каждом маршруте. Сумма следующего шага заранее неизвестна, поэтому
//! каждый своп — подсообщение с ответом: из событий пула контракт берёт,
//! сколько пришло (`token_bought`), и отдаёт ровно это в следующий пул.
//! Завысь пул эту сумму — следующий своп не найдёт средств, и откатится
//! всё. После последнего свопа контракт сверяет, что стартового актива
//! стало не меньше, чем было до маршрута минус вход плюс `min_return`,
//! где `min_return` больше входа. Иначе откатывается вся транзакция:
//! убыточный круг сейф не пропустит, даже если ошибся бот.
//!
//! CW20-разрешение выдаётся ровно на сумму свопа и в той же транзакции,
//! что и сам своп: висящего разрешения не остаётся. Заявки с CW20 на входе
//! (`send` с хуком `place`) не реализованы, пока не сверена схема хука.

use cosmwasm_schema::cw_serde;
use cosmwasm_std::{
    coin, to_json_binary, Addr, Binary, CosmosMsg, Deps, DepsMut, Empty, Env, MessageInfo,
    Reply, Response, StdError, StdResult, SubMsg, SubMsgResult, Uint128, WasmMsg,
};
use cw_storage_plus::{Item, Map};

use crate::record::{self, Action, TRADE_REPLY};
use crate::{runtime_authorized, Account, DAY};

const PAIRS: Map<&Addr, Pair> = Map::new("trade_pairs");
const LIMITS: Map<&str, AssetLimit> = Map::new("trade_limits");
/// Маршрут в работе. Живёт только внутри одной транзакции.
const ROUTE: Item<RouteState> = Item::new("trade_route");

/// Коды контрактов, пулы из которых годятся для маршрута без белого списка.
const ROUTE_CODES: Item<Vec<u64>> = Item::new("trade_route_codes");
/// Токены пулов маршрута вне белого списка: прочитаны у пула один раз.
const ROUTE_POOLS: Map<&Addr, Pair> = Map::new("trade_route_pools");

/// Ответ на своп шага маршрута.
pub const ROUTE_REPLY: u64 = 2;

/// Шагов в маршруте: 2 (два пула одной пары) … 4.
pub const MIN_HOPS: usize = 2;
pub const MAX_HOPS: usize = 4;

#[cw_serde]
pub enum Asset {
    Native(String),
    Cw20(Addr),
}

impl Asset {
    fn key(&self) -> String {
        match self {
            Asset::Native(denom) => format!("native:{denom}"),
            Asset::Cw20(addr) => format!("cw20:{addr}"),
        }
    }
}

/// Актив в сообщении владельца: адрес CW20 ещё строкой.
#[cw_serde]
pub enum AssetInput {
    Native(String),
    Cw20(String),
}

#[cw_serde]
pub struct Pair {
    /// Контракт заявок SPOT для этого пула.
    pub orders: Addr,
    pub token1: Asset,
    pub token2: Asset,
}

#[cw_serde]
pub struct AssetLimit {
    pub per_trade: Uint128,
    pub daily: Uint128,
    pub day: u64,
    pub spent: Uint128,
}

#[cw_serde]
#[derive(Copy)]
pub enum Side {
    Token1,
    Token2,
}

#[cw_serde]
pub enum Execute {
    /// Владелец: добавить или заменить пару.
    SetPair {
        pool: String,
        orders: String,
        token1: AssetInput,
        token2: AssetInput,
    },
    /// Владелец: убрать пару. Уже выставленные заявки можно отменить.
    RemovePair { pool: String },
    /// Владелец: пределы по активу. Нулевой суточный предел останавливает
    /// торговлю этим активом.
    SetLimit {
        asset: AssetInput,
        per_trade: Uint128,
        daily: Uint128,
    },
    /// Владелец: коды контрактов, из которых пулы годятся для маршрута без
    /// белого списка (код AMM-пула SPOT). Пустой список — только белый список.
    SetRouteCodes { codes: Vec<u64> },
    /// Владелец или рабочий ключ: своп в AMM-пуле.
    Swap {
        pool: String,
        input: Side,
        amount: Uint128,
        min_output: Uint128,
    },
    /// Владелец или рабочий ключ: лимитная заявка с родной монетой на входе.
    PlaceOrder {
        pool: String,
        input: Side,
        amount: Uint128,
        min_output: Uint128,
        /// 0 — до исполнения или отмены.
        expires: u64,
    },
    /// Владелец или рабочий ключ: исполнить свою заявку, когда достигнут
    /// `min_output`. Keeper SPOT наши заявки не обслуживает.
    ExecuteOrder { pool: String, id: u64 },
    /// Владелец или рабочий ключ: отменить свою заявку; остаток вернётся
    /// в сейф.
    CancelOrder { pool: String, id: u64 },
    /// Владелец или рабочий ключ: забыть открытую заявку пула, если её
    /// исполнил или отменил кто-то мимо сейфа. В послужной список такая
    /// сделка не попадает.
    ForgetOrder { pool: String },
    /// Владелец или рабочий ключ: круг из 2–4 свопов, атомарно, с проверкой
    /// возврата в конце. `min_return` — сколько стартового актива должно
    /// вернуться, строго больше `amount`.
    Route {
        hops: Vec<Hop>,
        amount: Uint128,
        min_return: Uint128,
    },
}

/// Шаг маршрута: пул из белого списка и сторона входа.
#[cw_serde]
pub struct Hop {
    pub pool: String,
    pub input: Side,
}

#[cw_serde]
struct Leg {
    pool: Addr,
    input: Side,
    given: Asset,
}

#[cw_serde]
struct RouteState {
    legs: Vec<Leg>,
    next: u32,
    start: Asset,
    /// Сколько стартового актива должно быть на счёте после маршрута.
    floor: Uint128,
    /// Сколько отдано в первый пул и сколько стартового актива осталось
    /// на счёте сразу после этого: по ним маршрут пишется в послужной список.
    #[serde(default)]
    amount: Uint128,
    #[serde(default)]
    base: Uint128,
}

#[cw_serde]
pub struct Policy {
    pub pairs: Vec<(Addr, Pair)>,
    pub limits: Vec<(String, AssetLimit)>,
    #[serde(default)]
    pub route_codes: Vec<u64>,
}

/// Ответ пула на `{"info":{}}`: нужны только токены, прочие поля пропускаем.
#[derive(serde::Deserialize)]
struct PoolInfo {
    token1_denom: PoolDenom,
    token2_denom: PoolDenom,
}

#[derive(serde::Deserialize)]
#[serde(rename_all = "snake_case")]
enum PoolDenom {
    Native(String),
    Cw20(String),
}

#[cw_serde]
enum PoolQuery {
    Info {},
}

#[cw_serde]
pub(crate) enum PoolExecute {
    Swap {
        /// У пула селектор с заглавной: "Token1" / "Token2".
        input_token: String,
        input_amount: Uint128,
        min_output: Uint128,
    },
}

#[cw_serde]
enum OrdersExecute {
    PlaceNative {
        input: OrderSide,
        amount: Uint128,
        min_output: Uint128,
        expires: u64,
        cycle_return: Option<Empty>,
        execution_fee: Option<Empty>,
    },
    Execute {
        id: u64,
    },
    Cancel {
        id: u64,
    },
}

/// У контракта заявок селектор строчными буквами, у пула — с заглавной.
#[cw_serde]
enum OrderSide {
    #[serde(rename = "token1")]
    Token1,
    #[serde(rename = "token2")]
    Token2,
}

#[cw_serde]
pub(crate) enum Cw20Execute {
    IncreaseAllowance {
        spender: String,
        amount: Uint128,
        expires: Option<Empty>,
    },
}

#[cw_serde]
enum Cw20Query {
    Balance { address: String },
}

#[cw_serde]
struct Cw20Balance {
    balance: Uint128,
}

fn bad(message: &str) -> StdError {
    StdError::generic_err(message)
}

fn asset(deps: Deps, input: AssetInput) -> StdResult<Asset> {
    Ok(match input {
        AssetInput::Native(denom) if !denom.is_empty() => Asset::Native(denom),
        AssetInput::Native(_) => return Err(bad("empty denom")),
        AssetInput::Cw20(addr) => Asset::Cw20(deps.api.addr_validate(&addr)?),
    })
}

pub(crate) fn pair(deps: Deps, pool: &str) -> StdResult<(Addr, Pair)> {
    let pool = deps.api.addr_validate(pool)?;
    let pair = PAIRS
        .may_load(deps.storage, &pool)?
        .ok_or_else(|| bad("pool is not allowed"))?;
    Ok((pool, pair))
}

/// Пул для маршрута: из белого списка, а если его там нет — пул из
/// разрешённого кода, токены которого читаются у самого пула.
fn route_pool(deps: DepsMut, pool: &str) -> StdResult<(Addr, Pair)> {
    let addr = deps.api.addr_validate(pool)?;
    if let Some(pair) = PAIRS.may_load(deps.storage, &addr)? {
        return Ok((addr, pair));
    }
    let codes = ROUTE_CODES.may_load(deps.storage)?.unwrap_or_default();
    let code = deps.querier.query_wasm_contract_info(addr.as_str())?.code_id;
    if !codes.contains(&code) {
        return Err(bad("pool is not allowed"));
    }
    if let Some(pair) = ROUTE_POOLS.may_load(deps.storage, &addr)? {
        return Ok((addr, pair));
    }
    let info: PoolInfo = deps.querier.query_wasm_smart(addr.as_str(), &PoolQuery::Info {})?;
    let token = |d: PoolDenom| -> StdResult<Asset> {
        Ok(match d {
            PoolDenom::Native(denom) if !denom.is_empty() => Asset::Native(denom),
            PoolDenom::Native(_) => return Err(bad("empty denom")),
            PoolDenom::Cw20(a) => Asset::Cw20(deps.api.addr_validate(&a)?),
        })
    };
    let pair = Pair {
        orders: addr.clone(),
        token1: token(info.token1_denom)?,
        token2: token(info.token2_denom)?,
    };
    if pair.token1 == pair.token2 {
        return Err(bad("pair needs two different assets"));
    }
    ROUTE_POOLS.save(deps.storage, &addr, &pair)?;
    Ok((addr, pair))
}

pub(crate) fn spend(deps: DepsMut, env: &Env, asset: &Asset, amount: Uint128) -> StdResult<()> {
    let key = asset.key();
    let mut limit = LIMITS
        .may_load(deps.storage, &key)?
        .ok_or_else(|| bad("asset has no trading limit"))?;
    if amount > limit.per_trade {
        return Err(bad("trade limit exceeded"));
    }
    let day = env.block.time.seconds() / DAY;
    if limit.day != day {
        limit.day = day;
        limit.spent = Uint128::zero();
    }
    limit.spent = limit.spent.checked_add(amount)?;
    if limit.spent > limit.daily {
        return Err(bad("daily trading limit exceeded"));
    }
    LIMITS.save(deps.storage, &key, &limit)
}

pub(crate) fn wasm(contract: &Addr, msg: &impl serde::Serialize, funds: Vec<cosmwasm_std::Coin>) -> StdResult<CosmosMsg> {
    Ok(WasmMsg::Execute {
        contract_addr: contract.to_string(),
        msg: to_json_binary(msg)?,
        funds,
    }
    .into())
}

fn holding(deps: Deps, env: &Env, asset: &Asset) -> StdResult<Uint128> {
    let me = env.contract.address.to_string();
    match asset {
        Asset::Native(denom) => Ok(deps.querier.query_balance(me, denom)?.amount),
        Asset::Cw20(token) => {
            let r: Cw20Balance = deps
                .querier
                .query_wasm_smart(token, &Cw20Query::Balance { address: me })?;
            Ok(r.balance)
        }
    }
}

fn sides(pair: &Pair, input: Side) -> (Asset, Asset) {
    match input {
        Side::Token1 => (pair.token1.clone(), pair.token2.clone()),
        Side::Token2 => (pair.token2.clone(), pair.token1.clone()),
    }
}

/// Своп в пуле: для CW20 разрешение ровно на сумму и сам своп.
fn swap_msgs(
    pool: &Addr,
    given: &Asset,
    input: Side,
    amount: Uint128,
    min_output: Uint128,
) -> StdResult<Vec<CosmosMsg>> {
    swap_parts(pool, given, input, amount, min_output).map(|(mut pre, swap)| {
        pre.push(swap);
        pre
    })
}

/// Разрешение (для CW20) отдельно от самого свопа: своп маршрута идёт
/// подсообщением с ответом.
fn swap_parts(
    pool: &Addr,
    given: &Asset,
    input: Side,
    amount: Uint128,
    min_output: Uint128,
) -> StdResult<(Vec<CosmosMsg>, CosmosMsg)> {
    let swap = PoolExecute::Swap {
        input_token: match input {
            Side::Token1 => "Token1".to_string(),
            Side::Token2 => "Token2".to_string(),
        },
        input_amount: amount,
        min_output,
    };
    Ok(match given {
        Asset::Native(denom) => (vec![], wasm(pool, &swap, vec![coin(amount.u128(), denom)])?),
        Asset::Cw20(token) => (
            vec![wasm(
                token,
                &Cw20Execute::IncreaseAllowance {
                    spender: pool.to_string(),
                    amount,
                    expires: None,
                },
                vec![],
            )?],
            wasm(pool, &swap, vec![])?,
        ),
    })
}

/// Своп шага маршрута: разрешение и своп с ответом.
fn route_swap(leg: &Leg, amount: Uint128) -> StdResult<Response> {
    let (pre, swap) = swap_parts(&leg.pool, &leg.given, leg.input, amount, Uint128::one())?;
    Ok(Response::new()
        .add_messages(pre)
        .add_submessage(SubMsg::reply_on_success(swap, ROUTE_REPLY)))
}

fn route(
    mut deps: DepsMut,
    env: &Env,
    hops: Vec<Hop>,
    amount: Uint128,
    min_return: Uint128,
) -> StdResult<Response> {
    if !(MIN_HOPS..=MAX_HOPS).contains(&hops.len()) {
        return Err(bad("route needs 2 to 4 hops"));
    }
    if amount.is_zero() || min_return <= amount {
        return Err(bad("min_return must exceed amount"));
    }
    if ROUTE.exists(deps.storage) {
        return Err(bad("route already in progress"));
    }
    let mut legs: Vec<Leg> = Vec::with_capacity(hops.len());
    let mut seen: Vec<Asset> = Vec::new();
    let mut carried: Option<Asset> = None;
    for hop in &hops {
        let (pool, pair) = route_pool(deps.branch(), &hop.pool)?;
        let (given, got) = sides(&pair, hop.input);
        if let Some(prev) = &carried {
            if *prev != given {
                return Err(bad("route hops do not connect"));
            }
        }
        if seen.contains(&given) {
            return Err(bad("route visits an asset twice"));
        }
        seen.push(given.clone());
        legs.push(Leg {
            pool,
            input: hop.input,
            given,
        });
        carried = Some(got);
    }
    let start = legs[0].given.clone();
    if carried.as_ref() != Some(&start) {
        return Err(bad("route must end in its start asset"));
    }
    spend(deps.branch(), env, &start, amount)?;
    let base = holding(deps.as_ref(), env, &start)?.checked_sub(amount)?;
    let floor = base.checked_add(min_return)?;
    let first = route_swap(&legs[0], amount)?;
    let pools = legs.iter().map(|l| l.pool.as_str()).collect::<Vec<_>>().join(",");
    ROUTE.save(
        deps.storage,
        &RouteState {
            legs,
            next: 1,
            start: start.clone(),
            floor,
            amount,
            base,
        },
    )?;
    Ok(first
        .add_attribute("action", "route")
        .add_attribute("pools", pools)
        .add_attribute("input", start.key())
        .add_attribute("amount", amount)
        .add_attribute("min_return", min_return))
}

/// Сколько пул отдал за своп: атрибут `token_bought` его события
/// (пул SPOT пишет его при свопе в любую сторону).
fn bought(reply: &Reply, pool: &Addr) -> StdResult<Uint128> {
    let SubMsgResult::Ok(res) = &reply.result else {
        return Err(bad("route hop failed"));
    };
    for ev in &res.events {
        if ev.ty != "wasm" {
            continue;
        }
        let mine = ev
            .attributes
            .iter()
            .any(|a| a.key == "_contract_address" && a.value == pool.as_str());
        if !mine {
            continue;
        }
        if let Some(a) = ev.attributes.iter().find(|a| a.key == "token_bought") {
            return a.value.parse::<u128>().map(Uint128::new).map_err(|_| bad("bad token_bought"));
        }
    }
    Err(bad("route hop reported no output"))
}

/// Ответ на своп шага: следующий своп на полученную сумму или, после
/// последнего, проверка возврата.
pub fn route_reply(deps: DepsMut, env: Env, reply: Reply) -> StdResult<Response> {
    let mut state = ROUTE.load(deps.storage).map_err(|_| bad("no route in progress"))?;
    let done = state.next as usize - 1;
    let leg = state.legs.get(done).ok_or_else(|| bad("route has no such hop"))?;
    let got = bought(&reply, &leg.pool)?;
    if got.is_zero() {
        return Err(bad("route hop returned nothing"));
    }
    if (state.next as usize) < state.legs.len() {
        let next = state.legs[state.next as usize].clone();
        state.next += 1;
        ROUTE.save(deps.storage, &state)?;
        return Ok(route_swap(&next, got)?
            .add_attribute("action", "route_step")
            .add_attribute("hop", (state.next - 1).to_string())
            .add_attribute("pool", next.pool)
            .add_attribute("amount", got));
    }
    let now = holding(deps.as_ref(), &env, &state.start)?;
    if now < state.floor {
        return Err(bad("route return below min_return"));
    }
    ROUTE.remove(deps.storage);
    let pools: Vec<&Addr> = state.legs.iter().map(|leg| &leg.pool).collect();
    let received = now.checked_sub(state.base)?;
    let attrs = record::record_route(
        deps,
        env.block.time.seconds(),
        &pools,
        &state.start,
        state.amount,
        &state.start,
        received,
    )?;
    Ok(Response::new()
        .add_attributes(attrs)
        .add_attribute("action", "route_check")
        .add_attribute("balance", now)
        .add_attribute("floor", state.floor))
}

pub fn execute(
    mut deps: DepsMut,
    env: &Env,
    info: &MessageInfo,
    account: &Account,
    action: Execute,
) -> StdResult<Response> {
    let owner = info.sender == account.owner;
    let owner_only = matches!(
        action,
        Execute::SetPair { .. }
            | Execute::RemovePair { .. }
            | Execute::SetLimit { .. }
            | Execute::SetRouteCodes { .. }
    );
    if owner_only && !owner {
        return Err(bad("owner required"));
    }
    if !owner && !runtime_authorized(account, &info.sender, env.block.time.seconds()) {
        return Err(bad("active runtime or owner required"));
    }
    match action {
        Execute::SetPair {
            pool,
            orders,
            token1,
            token2,
        } => {
            let pool = deps.api.addr_validate(&pool)?;
            let pair = Pair {
                orders: deps.api.addr_validate(&orders)?,
                token1: asset(deps.as_ref(), token1)?,
                token2: asset(deps.as_ref(), token2)?,
            };
            if pair.token1 == pair.token2 {
                return Err(bad("pair needs two different assets"));
            }
            PAIRS.save(deps.storage, &pool, &pair)?;
            Ok(Response::new()
                .add_attribute("action", "set_pair")
                .add_attribute("pool", pool))
        }
        Execute::RemovePair { pool } => {
            let pool = deps.api.addr_validate(&pool)?;
            PAIRS.remove(deps.storage, &pool);
            Ok(Response::new()
                .add_attribute("action", "remove_pair")
                .add_attribute("pool", pool))
        }
        Execute::SetLimit {
            asset: input,
            per_trade,
            daily,
        } => {
            let key = asset(deps.as_ref(), input)?.key();
            let previous = LIMITS.may_load(deps.storage, &key)?;
            LIMITS.save(
                deps.storage,
                &key,
                &AssetLimit {
                    per_trade,
                    daily,
                    day: previous.as_ref().map_or(0, |l| l.day),
                    spent: previous.map_or(Uint128::zero(), |l| l.spent),
                },
            )?;
            Ok(Response::new()
                .add_attribute("action", "set_trade_limit")
                .add_attribute("asset", key))
        }
        Execute::SetRouteCodes { mut codes } => {
            codes.sort_unstable();
            codes.dedup();
            let list = codes.iter().map(u64::to_string).collect::<Vec<_>>().join(",");
            ROUTE_CODES.save(deps.storage, &codes)?;
            Ok(Response::new()
                .add_attribute("action", "set_route_codes")
                .add_attribute("codes", list))
        }
        Execute::Swap {
            pool,
            input,
            amount,
            min_output,
        } => {
            if amount.is_zero() || min_output.is_zero() {
                return Err(bad("amount and min_output must be positive"));
            }
            let (pool, pair) = pair(deps.as_ref(), &pool)?;
            let (given, _) = sides(&pair, input);
            spend(deps.branch(), env, &given, amount)?;
            record::before(deps.branch(), env, &pool, &pair, Action::Swap)?;
            let mut messages = swap_msgs(&pool, &given, input, amount, min_output)?;
            let swap = messages.pop().expect("swap message");
            Ok(Response::new()
                .add_messages(messages)
                .add_submessage(SubMsg::reply_on_success(swap, TRADE_REPLY))
                .add_attribute("action", "swap")
                .add_attribute("pool", pool)
                .add_attribute("input", given.key())
                .add_attribute("amount", amount)
                .add_attribute("min_output", min_output))
        }
        Execute::PlaceOrder {
            pool,
            input,
            amount,
            min_output,
            expires,
        } => {
            if amount.is_zero() || min_output.is_zero() {
                return Err(bad("amount and min_output must be positive"));
            }
            let (pool, pair) = pair(deps.as_ref(), &pool)?;
            let (given, side) = match input {
                Side::Token1 => (pair.token1.clone(), OrderSide::Token1),
                Side::Token2 => (pair.token2.clone(), OrderSide::Token2),
            };
            let Asset::Native(denom) = &given else {
                return Err(bad("orders with cw20 input are not supported yet"));
            };
            record::before(deps.branch(), env, &pool, &pair, Action::PlaceOrder)?;
            spend(deps.branch(), env, &given, amount)?;
            let place = OrdersExecute::PlaceNative {
                input: side,
                amount,
                min_output,
                expires,
                cycle_return: None,
                execution_fee: None,
            };
            Ok(Response::new()
                .add_submessage(SubMsg::reply_on_success(
                    wasm(&pair.orders, &place, vec![coin(amount.u128(), denom)])?,
                    TRADE_REPLY,
                ))
                .add_attribute("action", "place_order")
                .add_attribute("pool", pool)
                .add_attribute("orders", pair.orders)
                .add_attribute("amount", amount)
                .add_attribute("min_output", min_output))
        }
        Execute::ExecuteOrder { pool, id } => {
            let (pool, pair) = pair(deps.as_ref(), &pool)?;
            record::before(deps.branch(), env, &pool, &pair, Action::CloseOrder)?;
            Ok(Response::new()
                .add_submessage(SubMsg::reply_on_success(
                    wasm(&pair.orders, &OrdersExecute::Execute { id }, vec![])?,
                    TRADE_REPLY,
                ))
                .add_attribute("action", "execute_order")
                .add_attribute("order_id", id.to_string()))
        }
        Execute::CancelOrder { pool, id } => {
            let (pool, pair) = pair(deps.as_ref(), &pool)?;
            record::before(deps.branch(), env, &pool, &pair, Action::CloseOrder)?;
            Ok(Response::new()
                .add_submessage(SubMsg::reply_on_success(
                    wasm(&pair.orders, &OrdersExecute::Cancel { id }, vec![])?,
                    TRADE_REPLY,
                ))
                .add_attribute("action", "cancel_order")
                .add_attribute("order_id", id.to_string()))
        }
        Execute::Route {
            hops,
            amount,
            min_return,
        } => route(deps, env, hops, amount, min_return),
        Execute::ForgetOrder { pool } => {
            let pool = deps.api.addr_validate(&pool)?;
            record::forget_order(deps.branch(), &pool)?;
            Ok(Response::new()
                .add_attribute("action", "forget_order")
                .add_attribute("pool", pool))
        }
    }
}

pub fn query(deps: Deps) -> StdResult<Binary> {
    let pairs = PAIRS
        .range(deps.storage, None, None, cosmwasm_std::Order::Ascending)
        .collect::<StdResult<Vec<_>>>()?;
    let limits = LIMITS
        .range(deps.storage, None, None, cosmwasm_std::Order::Ascending)
        .collect::<StdResult<Vec<_>>>()?;
    let route_codes = ROUTE_CODES.may_load(deps.storage)?.unwrap_or_default();
    to_json_binary(&Policy {
        pairs,
        limits,
        route_codes,
    })
}
