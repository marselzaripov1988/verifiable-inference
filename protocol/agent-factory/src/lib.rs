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
/// `token_uri` будущего NFT агента — для reply.
const PENDING_URI: Item<Option<String>> = Item::new("pending_uri");
/// Все созданные аккаунты: адрес аккаунта -> кто создал.
const ACCOUNTS: Map<&Addr, Addr> = Map::new("accounts");
/// Индекс по создателю.
const BY_CREATOR: Map<(&Addr, &Addr), Empty> = Map::new("by_creator");
const COUNT: Item<u64> = Item::new("count");

const CREATE_REPLY: u64 = 1;
const PAGE_MAX: u32 = 30;
const LABEL_MAX: usize = 128;
const URI_MAX: usize = 512;

#[cw_serde]
pub struct Config {
    /// Кто может сменить настройки (новая версия кода аккаунта, реестр).
    pub admin: Addr,
    pub account_code_id: u64,
    /// Реестр по умолчанию для новых аккаунтов.
    pub registry: Addr,
    /// Коллекция NFT агентов. Задана — фабрика создаёт сейф в режиме
    /// коллекции и в той же сделке минтит его NFT создателю. Фабрика
    /// должна быть минтером коллекции.
    #[serde(default)]
    pub collection: Option<Addr>,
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
        /// Ссылка на JSON карточки агента (имя, картинка, описание) для NFT.
        token_uri: Option<String>,
        /// Пары, пределы, разрешение рабочему ключу и пополнение его
        /// баланса из приложенных монет: всё одной подписью.
        setup: Option<AccountSetup>,
    },
    UpdateConfig {
        account_code_id: Option<u64>,
        registry: Option<String>,
        admin: Option<String>,
        collection: Option<String>,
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
/// Поля `setup` те же, что у `agent_account::Setup`.
#[cw_serde]
#[derive(Default)]
pub struct AccountSetup {
    #[serde(default)]
    pub pairs: Vec<PairSetup>,
    #[serde(default)]
    pub limits: Vec<LimitSetup>,
    pub runtime: Option<RuntimeSetup>,
    #[serde(default)]
    pub runtime_funds: Uint128,
}

#[cw_serde]
pub enum AssetInput {
    Native(String),
    Cw20(String),
}

#[cw_serde]
pub struct PairSetup {
    pub pool: String,
    pub orders: String,
    pub token1: AssetInput,
    pub token2: AssetInput,
}

#[cw_serde]
pub struct LimitSetup {
    pub asset: AssetInput,
    pub per_trade: Uint128,
    pub daily: Uint128,
}

#[cw_serde]
pub struct RuntimeSetup {
    pub address: String,
    pub expires_at: u64,
}

#[cw_serde]
struct AccountInstantiate {
    registry: String,
    daily_limit: Uint128,
    owner: Option<String>,
    collection: Option<String>,
    /// Код сейфа до этой версии поля не знает и отверг бы его, поэтому
    /// пустое не пишется.
    #[serde(skip_serializing_if = "Option::is_none")]
    setup: Option<AccountSetup>,
}

/// `Mint` коллекции CW721 (cw721-base 0.18).
#[cw_serde]
enum CollectionExecute {
    Mint {
        token_id: String,
        owner: String,
        token_uri: Option<String>,
        extension: Option<Empty>,
    },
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
            collection: None,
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
            token_uri,
            setup,
        } => {
            if matches!(token_uri, Some(ref uri) if uri.is_empty() || uri.len() > URI_MAX) {
                return Err(bad("token_uri must be 1..512 bytes"));
            }
            if token_uri.is_some() && config.collection.is_none() {
                return Err(bad("token_uri needs a collection"));
            }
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
            PENDING_URI.save(deps.storage, &token_uri)?;
            let create = WasmMsg::Instantiate {
                admin: None,
                code_id: config.account_code_id,
                msg: to_json_binary(&AccountInstantiate {
                    registry,
                    daily_limit,
                    owner: Some(info.sender.to_string()),
                    collection: config.collection.map(Addr::into_string),
                    setup,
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
            collection,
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
            if let Some(collection) = collection {
                config.collection = Some(deps.api.addr_validate(&collection)?);
            }
            CONFIG.save(deps.storage, &config)?;
            Ok(Response::new().add_attribute("action", "update_config"))
        }
    }
}

/// Новый код фабрики на прежнем адресе: список аккаунтов и право выпускать
/// NFT остаются. Формат хранения не менялся.
#[entry_point]
pub fn migrate(deps: DepsMut, _env: Env, _msg: Empty) -> StdResult<Response> {
    CONFIG.load(deps.storage)?;
    Ok(Response::new().add_attribute("action", "migrate"))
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
    let token_uri = PENDING_URI.may_load(deps.storage)?.flatten();
    PENDING_URI.remove(deps.storage);
    ACCOUNTS.save(deps.storage, &account, &creator)?;
    BY_CREATOR.save(deps.storage, (&creator, &account), &Empty {})?;
    COUNT.update(deps.storage, |count| -> StdResult<u64> { Ok(count + 1) })?;
    let mut response = Response::new();
    // NFT минтится в той же сделке: сейф без NFT в режиме коллекции не
    // откроется ни для кого, поэтому сбой минта откатывает и создание.
    if let Some(collection) = CONFIG.load(deps.storage)?.collection {
        response = response.add_message(WasmMsg::Execute {
            contract_addr: collection.into_string(),
            msg: to_json_binary(&CollectionExecute::Mint {
                token_id: account.to_string(),
                owner: creator.to_string(),
                token_uri,
                extension: None,
            })?,
            funds: vec![],
        });
    }
    Ok(response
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
