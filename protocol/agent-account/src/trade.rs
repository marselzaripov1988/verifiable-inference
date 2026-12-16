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
//! CW20-разрешение выдаётся ровно на сумму свопа и в той же транзакции,
//! что и сам своп: висящего разрешения не остаётся. Заявки с CW20 на входе
//! (`send` с хуком `place`) не реализованы, пока не сверена схема хука.

use cosmwasm_schema::cw_serde;
use cosmwasm_std::{
    coin, to_json_binary, Addr, Binary, CosmosMsg, Deps, DepsMut, Empty, Env, MessageInfo,
    Response, StdError, StdResult, SubMsg, Uint128, WasmMsg,
};
use cw_storage_plus::Map;

use crate::record::{self, Action, TRADE_REPLY};
use crate::{runtime_authorized, Account, DAY};

const PAIRS: Map<&Addr, Pair> = Map::new("trade_pairs");
const LIMITS: Map<&str, AssetLimit> = Map::new("trade_limits");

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
    /// Владелец или рабочий ключ: маршрут из 2–4 свопов одной сделкой.
    /// `amount` — сколько отдать в первый пул, `min_output` — сколько
    /// должно прийти из последнего, иначе откат всей сделки.
    Route {
        hops: Vec<crate::route::Hop>,
        amount: Uint128,
        min_output: Uint128,
    },
}

#[cw_serde]
pub struct Policy {
    pub pairs: Vec<(Addr, Pair)>,
    pub limits: Vec<(String, AssetLimit)>,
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
        Execute::SetPair { .. } | Execute::RemovePair { .. } | Execute::SetLimit { .. }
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
            let given = match input {
                Side::Token1 => pair.token1.clone(),
                Side::Token2 => pair.token2.clone(),
            };
            spend(deps.branch(), env, &given, amount)?;
            let swap = PoolExecute::Swap {
                input_token: match input {
                    Side::Token1 => "Token1".to_string(),
                    Side::Token2 => "Token2".to_string(),
                },
                input_amount: amount,
                min_output,
            };
            record::before(deps.branch(), env, &pool, &pair, Action::Swap)?;
            let mut response = Response::new();
            let funds = match &given {
                Asset::Native(denom) => vec![coin(amount.u128(), denom)],
                Asset::Cw20(token) => {
                    response = response.add_message(wasm(
                        token,
                        &Cw20Execute::IncreaseAllowance {
                            spender: pool.to_string(),
                            amount,
                            expires: None,
                        },
                        vec![],
                    )?);
                    vec![]
                }
            };
            Ok(response
                .add_submessage(SubMsg::reply_on_success(wasm(&pool, &swap, funds)?, TRADE_REPLY))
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
            min_output,
        } => crate::route::start(deps.branch(), env, hops, amount, min_output),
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
    to_json_binary(&Policy { pairs, limits })
}
