//! Фабрика аккаунтов агента.
//!
//! Axiome Connect подписывает только `execute`, а не `instantiate`, поэтому
//! пользователь мини-приложения не может сам создать контракт
//! `agent-account`. Фабрика делает это за него одним вызовом
//! `create_account` и записывает владельцем аккаунта того, кто вызвал.
//!
//! Создаваемый аккаунт не получает администратора (admin = None): иначе
//! после передачи аккаунта новому владельцу прежний мог бы заменить код
//! через migrate и вывести средства.

use cosmwasm_schema::{cw_serde, QueryResponses};
use cosmwasm_std::{
    entry_point, to_json_binary, Addr, Binary, Deps, DepsMut, Empty, Env, MessageInfo, Order,
    Reply, Response, StdError, StdResult, SubMsg, SubMsgResult, Uint128, WasmMsg,
};
use cw_storage_plus::{Bound, Item, Map};

const CONFIG: Item<Config> = Item::new("config");
/// Кто вызывает create_account в текущей сделке — для reply.
const PENDING: Item<Addr> = Item::new("pending");
/// Все созданные аккаунты: адрес аккаунта -> кто создал.
const ACCOUNTS: Map<&Addr, Addr> = Map::new("accounts");
/// Индекс по создателю.
const BY_CREATOR: Map<(&Addr, &Addr), Empty> = Map::new("by_creator");
const COUNT: Item<u64> = Item::new("count");

const CREATE_REPLY: u64 = 1;
const PAGE_MAX: u32 = 30;
const LABEL_MAX: usize = 128;

#[cw_serde]
pub struct Config {
    /// Кто может сменить настройки (новая версия кода аккаунта, реестр).
    pub admin: Addr,
    pub account_code_id: u64,
    /// Реестр по умолчанию для новых аккаунтов.
    pub registry: Addr,
}

#[cw_serde]
pub struct InstantiateMsg {
    pub account_code_id: u64,
    pub registry: String,
    /// Без поля — тот, кто создаёт фабрику.
    pub admin: Option<String>,
}

#[cw_serde]
pub enum ExecuteMsg {
    /// Создать аккаунт агента. Владелец — отправитель. Монеты, приложенные
    /// к вызову, переходят на счёт нового аккаунта.
    CreateAccount {
        daily_limit: Uint128,
        /// Без поля — реестр фабрики.
        registry: Option<String>,
        label: Option<String>,
    },
    UpdateConfig {
        account_code_id: Option<u64>,
        registry: Option<String>,
        admin: Option<String>,
    },
}

#[cw_serde]
#[derive(QueryResponses)]
pub enum QueryMsg {
    #[returns(Config)]
    Config {},
    /// Аккаунты, созданные адресом. Текущего владельца аккаунта
    /// показывает сам аккаунт (`owner_of`): его можно передать.
    #[returns(AccountsResponse)]
    AccountsOf {
        creator: String,
        start_after: Option<String>,
        limit: Option<u32>,
    },
    /// Создан ли контракт этой фабрикой. Позволяет шлюзу и мини-приложению
    /// доверять коду аккаунта без сверки code_id.
    #[returns(Option<Addr>)]
    CreatorOf { account: String },
    #[returns(u64)]
    Count {},
}

#[cw_serde]
pub struct AccountsResponse {
    pub accounts: Vec<Addr>,
}

/// Тело instantiate аккаунта. Совпадает с `agent_account::InstantiateMsg`;
/// объявлено здесь, чтобы фабрика не тянула код аккаунта в свой wasm.
#[cw_serde]
struct AccountInstantiate {
    registry: String,
    daily_limit: Uint128,
    owner: Option<String>,
}

fn bad(message: &str) -> StdError {
    StdError::generic_err(message)
}

#[entry_point]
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
    CONFIG.save(
        deps.storage,
        &Config {
            admin,
            account_code_id: msg.account_code_id,
            registry: deps.api.addr_validate(&msg.registry)?,
        },
    )?;
    COUNT.save(deps.storage, &0)?;
    Ok(Response::new().add_attribute("action", "instantiate"))
}

#[entry_point]
pub fn execute(deps: DepsMut, _env: Env, info: MessageInfo, msg: ExecuteMsg) -> StdResult<Response> {
    let mut config = CONFIG.load(deps.storage)?;
    match msg {
        ExecuteMsg::CreateAccount {
            daily_limit,
            registry,
            label,
        } => {
            let registry = match registry {
                Some(registry) => deps.api.addr_validate(&registry)?.into_string(),
                None => config.registry.into_string(),
            };
            let count = COUNT.load(deps.storage)?;
            let label = match label {
                Some(label) if label.trim().is_empty() || label.len() > LABEL_MAX => {
                    return Err(bad("label must be 1..128 bytes"))
                }
                Some(label) => label,
                None => format!("agent-account {}", count + 1),
            };
            PENDING.save(deps.storage, &info.sender)?;
            let create = WasmMsg::Instantiate {
                admin: None,
                code_id: config.account_code_id,
                msg: to_json_binary(&AccountInstantiate {
                    registry,
                    daily_limit,
                    owner: Some(info.sender.to_string()),
                })?,
                funds: info.funds,
                label,
            };
            Ok(Response::new()
                .add_submessage(SubMsg::reply_on_success(create, CREATE_REPLY))
                .add_attribute("action", "create_account")
                .add_attribute("owner", info.sender))
        }
        ExecuteMsg::UpdateConfig {
            account_code_id,
            registry,
            admin,
        } => {
            if info.sender != config.admin {
                return Err(bad("admin required"));
            }
            if !info.funds.is_empty() {
                return Err(bad("no funds expected"));
            }
            if let Some(code_id) = account_code_id {
                config.account_code_id = code_id;
            }
            if let Some(registry) = registry {
                config.registry = deps.api.addr_validate(&registry)?;
            }
            if let Some(admin) = admin {
                config.admin = deps.api.addr_validate(&admin)?;
            }
            CONFIG.save(deps.storage, &config)?;
            Ok(Response::new().add_attribute("action", "update_config"))
        }
    }
}

#[entry_point]
pub fn reply(deps: DepsMut, _env: Env, reply: Reply) -> StdResult<Response> {
    if reply.id != CREATE_REPLY {
        return Err(bad("unknown reply"));
    }
    let SubMsgResult::Ok(result) = reply.result else {
        return Err(bad("account creation failed"));
    };
    let address = result
        .events
        .iter()
        .filter(|event| event.ty == "instantiate")
        .flat_map(|event| event.attributes.iter())
        .find(|attr| attr.key == "_contract_address")
        .map(|attr| attr.value.clone())
        .ok_or_else(|| bad("no contract address in reply"))?;
    let account = deps.api.addr_validate(&address)?;
    let creator = PENDING.load(deps.storage)?;
    PENDING.remove(deps.storage);
    ACCOUNTS.save(deps.storage, &account, &creator)?;
    BY_CREATOR.save(deps.storage, (&creator, &account), &Empty {})?;
    COUNT.update(deps.storage, |count| -> StdResult<u64> { Ok(count + 1) })?;
    Ok(Response::new()
        .set_data(to_json_binary(&account)?)
        .add_attribute("account", account))
}

#[entry_point]
pub fn query(deps: Deps, _env: Env, msg: QueryMsg) -> StdResult<Binary> {
    match msg {
        QueryMsg::Config {} => to_json_binary(&CONFIG.load(deps.storage)?),
        QueryMsg::AccountsOf {
            creator,
            start_after,
            limit,
        } => {
            let creator = deps.api.addr_validate(&creator)?;
            let start = start_after
                .map(|addr| deps.api.addr_validate(&addr))
                .transpose()?;
            let limit = limit.unwrap_or(PAGE_MAX).min(PAGE_MAX) as usize;
            let accounts = BY_CREATOR
                .prefix(&creator)
                .keys(deps.storage, start.as_ref().map(Bound::exclusive), None, Order::Ascending)
                .take(limit)
                .collect::<StdResult<Vec<_>>>()?;
            to_json_binary(&AccountsResponse { accounts })
        }
        QueryMsg::CreatorOf { account } => {
            let account = deps.api.addr_validate(&account)?;
            to_json_binary(&ACCOUNTS.may_load(deps.storage, &account)?)
        }
        QueryMsg::Count {} => to_json_binary(&COUNT.load(deps.storage)?),
    }
}

#[cfg(test)]
mod tests;
