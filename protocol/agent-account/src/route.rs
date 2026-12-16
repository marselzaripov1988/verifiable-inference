//! Маршрут: цепочка свопов в 2–4 пулах одной сделкой.
//!
//! Агент сам выбирает путь по ликвидности (например, AXM → A → B → AXM
//! для арбитража по кругу или AXM → A → B, если так выгоднее прямого
//! пула). Сейф исполняет шаги по очереди: после каждого свопа (`reply`) он
//! смотрит, сколько пришло, и отдаёт ровно это следующему пулу. На
//! последнем шаге итог сравнивается с `min_output`; если меньше, вся
//! сделка откатывается, будто маршрута не было. Промежуточные шаги идут с
//! `min_output` = 1: защищает итог, а не отдельный шаг.
//!
//! Ограничения те же, что у одиночного свопа: каждый пул из белого списка
//! владельца, на входной актив — предел на сделку и суточный предел.
//! Промежуточные активы пределов не расходуют: в сейфе они не остаются.

use cosmwasm_schema::cw_serde;
use cosmwasm_std::{
    coin, Addr, Deps, DepsMut, Env, Reply, Response, StdError, StdResult, SubMsg, SubMsgResult,
    Uint128,
};
use cw_storage_plus::Item;

use crate::record;
use crate::trade::{self, Asset, Cw20Execute, PoolExecute, Side};

pub const ROUTE_REPLY: u64 = 2;
pub const HOPS_MIN: usize = 2;
pub const HOPS_MAX: usize = 4;

const STATE: Item<RouteState> = Item::new("route_state");

#[cw_serde]
pub struct Hop {
    pub pool: String,
    /// Какой токен пары отдаём в этом пуле.
    pub input: Side,
}

#[cw_serde]
struct Step {
    pool: Addr,
    input: Side,
    give: Asset,
    get: Asset,
}

#[cw_serde]
struct RouteState {
    steps: Vec<Step>,
    /// Какой шаг сейчас исполняется.
    index: usize,
    /// Баланс выходного актива текущего шага до него.
    before: Uint128,
    amount_in: Uint128,
    min_output: Uint128,
}

fn bad(message: &str) -> StdError {
    StdError::generic_err(message)
}

/// Проверить маршрут, списать предел входного актива и отправить первый шаг.
pub fn start(
    mut deps: DepsMut,
    env: &Env,
    hops: Vec<Hop>,
    amount: Uint128,
    min_output: Uint128,
) -> StdResult<Response> {
    if !(HOPS_MIN..=HOPS_MAX).contains(&hops.len()) {
        return Err(bad("route must have 2..4 hops"));
    }
    if amount.is_zero() || min_output.is_zero() {
        return Err(bad("amount and min_output must be positive"));
    }
    let mut steps: Vec<Step> = Vec::with_capacity(hops.len());
    for hop in hops {
        let (pool, pair) = trade::pair(deps.as_ref(), &hop.pool)?;
        if steps.iter().any(|step| step.pool == pool) {
            return Err(bad("a pool may appear once in a route"));
        }
        let (give, get) = match hop.input {
            Side::Token1 => (pair.token1, pair.token2),
            Side::Token2 => (pair.token2, pair.token1),
        };
        if let Some(last) = steps.last() {
            if last.get != give {
                return Err(bad("each hop must spend what the previous one bought"));
            }
        }
        steps.push(Step {
            pool,
            input: hop.input,
            give,
            get,
        });
    }
    trade::spend(deps.branch(), env, &steps[0].give, amount)?;
    let route = steps
        .iter()
        .map(|step| step.pool.as_str())
        .collect::<Vec<_>>()
        .join(",");
    let mut state = RouteState {
        steps,
        index: 0,
        before: Uint128::zero(),
        amount_in: amount,
        min_output,
    };
    let messages = dispatch(deps.as_ref(), env, &mut state, amount)?;
    STATE.save(deps.storage, &state)?;
    Ok(Response::new()
        .add_submessages(messages)
        .add_attribute("action", "route")
        .add_attribute("route", route)
        .add_attribute("amount", amount)
        .add_attribute("min_output", min_output))
}

/// Сообщения текущего шага: разрешение CW20 (если нужно) и своп с ответом.
fn dispatch(deps: Deps, env: &Env, state: &mut RouteState, amount: Uint128) -> StdResult<Vec<SubMsg>> {
    let step = &state.steps[state.index];
    state.before = record::balance(deps, env, &step.get)?;
    let swap = PoolExecute::Swap {
        input_token: match step.input {
            Side::Token1 => "Token1".to_string(),
            Side::Token2 => "Token2".to_string(),
        },
        input_amount: amount,
        min_output: Uint128::one(),
    };
    let mut messages = vec![];
    let funds = match &step.give {
        Asset::Native(denom) => vec![coin(amount.u128(), denom)],
        Asset::Cw20(token) => {
            messages.push(SubMsg::new(trade::wasm(
                token,
                &Cw20Execute::IncreaseAllowance {
                    spender: step.pool.to_string(),
                    amount,
                    expires: None,
                },
                vec![],
            )?));
            vec![]
        }
    };
    messages.push(SubMsg::reply_on_success(
        trade::wasm(&step.pool, &swap, funds)?,
        ROUTE_REPLY,
    ));
    Ok(messages)
}

pub fn reply(deps: DepsMut, env: Env, reply: Reply) -> StdResult<Response> {
    if let SubMsgResult::Err(err) = reply.result {
        return Err(bad(&err));
    }
    let mut state = STATE.load(deps.storage)?;
    let step = &state.steps[state.index];
    let after = record::balance(deps.as_ref(), &env, &step.get)?;
    let received = after.checked_sub(state.before).unwrap_or_default();
    if received.is_zero() {
        return Err(bad("route hop returned nothing"));
    }
    if state.index + 1 < state.steps.len() {
        state.index += 1;
        let messages = dispatch(deps.as_ref(), &env, &mut state, received)?;
        STATE.save(deps.storage, &state)?;
        return Ok(Response::new().add_submessages(messages));
    }
    // Последний шаг: итог не меньше обещанного, иначе откат всей сделки.
    if received < state.min_output {
        return Err(bad("route output below min_output"));
    }
    STATE.remove(deps.storage);
    let pools: Vec<&Addr> = state.steps.iter().map(|step| &step.pool).collect();
    let first = &state.steps[0].give;
    let last = &state.steps[state.steps.len() - 1].get;
    let attrs = record::record_route(
        deps,
        env.block.time.seconds(),
        &pools,
        first,
        state.amount_in,
        last,
        received,
    )?;
    Ok(Response::new()
        .add_attributes(attrs)
        .add_attribute("route_output", received))
}
