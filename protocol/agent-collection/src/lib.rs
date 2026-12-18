//! Коллекция NFT агентов.
//!
//! Обычный CW721 (cw721-base 0.18) с двумя отличиями:
//!
//! - `token_id` — адрес сейфа агента (`agent-account`), а минтит только
//!   фабрика: её делают минтером при развёртывании коллекции;
//! - сжигание запрещено: сейф без держателя NFT остался бы без владельца
//!   навсегда вместе с монетами на нём.
//!
//! Сейф сам спрашивает у коллекции `owner_of` и считает владельцем того,
//! кого она назовёт. Поэтому продажа, перевод или передача в эскроу рынка
//! меняют права на сейф без отдельного вызова.

use cosmwasm_std::{Binary, Deps, DepsMut, Empty, Env, MessageInfo, Response, StdResult};
#[cfg(not(feature = "library"))]
use cosmwasm_std::entry_point;
use cw721_base::{ContractError, Cw721Contract, Extension};

pub use cw721_base::{InstantiateMsg, QueryMsg as BaseQueryMsg};

pub type ExecuteMsg = cw721_base::ExecuteMsg<Extension, Empty>;
pub type QueryMsg = cw721_base::QueryMsg<Empty>;

const CONTRACT_NAME: &str = "agent-collection";
const CONTRACT_VERSION: &str = env!("CARGO_PKG_VERSION");

fn tract<'a>() -> Cw721Contract<'a, Extension, Empty, Empty, Empty> {
    Cw721Contract::default()
}

#[cfg_attr(not(feature = "library"), entry_point)]
pub fn instantiate(
    deps: DepsMut,
    env: Env,
    info: MessageInfo,
    msg: InstantiateMsg,
) -> StdResult<Response> {
    cw2::set_contract_version(deps.storage, CONTRACT_NAME, CONTRACT_VERSION)?;
    tract().instantiate(deps, env, info, msg)
}

#[cfg_attr(not(feature = "library"), entry_point)]
pub fn execute(
    deps: DepsMut,
    env: Env,
    info: MessageInfo,
    msg: ExecuteMsg,
) -> Result<Response, ContractError> {
    if let ExecuteMsg::Burn { .. } = msg {
        return Err(ContractError::Std(cosmwasm_std::StdError::generic_err(
            "agent NFTs cannot be burned",
        )));
    }
    if !info.funds.is_empty() {
        return Err(ContractError::Std(cosmwasm_std::StdError::generic_err(
            "no funds expected",
        )));
    }
    tract().execute(deps, env, info, msg)
}

#[cfg_attr(not(feature = "library"), entry_point)]
pub fn query(deps: Deps, env: Env, msg: QueryMsg) -> StdResult<Binary> {
    tract().query(deps, env, msg)
}
