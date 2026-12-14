use cosmwasm_schema::{cw_serde, QueryResponses};
use cosmwasm_std::{
    coin, entry_point, to_json_binary, Addr, BankMsg, Binary, Deps, DepsMut, Env, MessageInfo,
    Response, StdError, StdResult, Uint128, WasmMsg,
};
use cw_storage_plus::Item;

#[cfg(feature = "ica")]
mod ica;
pub mod trade;

const DENOM: &str = "uaxm";
const TOKEN_ID: &str = "1";
pub(crate) const DAY: u64 = 86_400;
const STATE: Item<Account> = Item::new("account");

#[cw_serde]
pub struct InstantiateMsg {
    pub registry: String,
    pub daily_limit: Uint128,
    /// Владелец аккаунта. Без поля — тот, кто создаёт. Фабрика передаёт
    /// сюда адрес пользователя: создаёт она, а владеет он.
    pub owner: Option<String>,
    /// Коллекция NFT агентов (`agent-collection`). С ней владельцем сейфа
    /// считается держатель токена с `token_id` = адрес сейфа, а передача
    /// и продажа идут через коллекцию. Без поля — прежний режим «токена №1».
    pub collection: Option<String>,
}

#[cw_serde]
pub enum ExecuteMsg {
    #[cfg(feature = "ica")]
    Ica(ica::Execute),
    /// Торговля в SPOT AXIOME: пары, пределы, своп, заявки.
    Trade(trade::Execute),
    TransferNft {
        recipient: String,
        token_id: String,
    },
    SetRuntime {
        address: String,
        expires_at: u64,
    },
    RevokeRuntime {},
    SetDailyLimit {
        amount: Uint128,
    },
    SubmitJob {
        prompt_hash: String,
        prompt_uri: String,
        price: Uint128,
    },
    CancelJob {
        job_id: u64,
    },
    Withdraw {
        amount: Uint128,
    },
    /// Владелец: вывести CW20, купленный агентом.
    WithdrawCw20 {
        token: String,
        amount: Uint128,
    },
}

#[cw_serde]
#[derive(QueryResponses)]
pub enum QueryMsg {
    #[cfg(feature = "ica")]
    #[returns(Option<ica::Policy>)]
    IcaPolicy {},
    #[returns(OwnerOfResponse)]
    OwnerOf {
        token_id: String,
        include_expired: Option<bool>,
    },
    #[returns(Account)]
    Account {},
    #[returns(bool)]
    CanReadResult { address: String },
    #[returns(trade::Policy)]
    TradePolicy {},
}

#[cw_serde]
pub struct OwnerOfResponse {
    pub owner: Addr,
    pub approvals: Vec<cosmwasm_std::Empty>,
}

#[cw_serde]
pub struct Account {
    pub owner: Addr,
    pub registry: Addr,
    pub runtime: Option<Runtime>,
    pub ownership_epoch: u64,
    pub daily_limit: Uint128,
    pub spending_day: u64,
    pub spent: Uint128,
    /// Коллекция NFT, если сейф создан в режиме коллекции.
    #[serde(default)]
    pub collection: Option<Addr>,
}

#[cw_serde]
pub struct Runtime {
    pub address: Addr,
    pub expires_at: u64,
}

#[cw_serde]
enum RegistryQuery {
    Config {},
}

#[cw_serde]
enum Settlement {
    Native(String),
    Cw20(String),
}

#[derive(serde::Deserialize)]
struct RegistryConfig {
    settlement: Settlement,
    verifier_fee_bps: u16,
}

#[cw_serde]
enum RegistryExecute {
    CancelJob {
        job_id: u64,
    },
    SubmitJob {
        prompt_hash: String,
        prompt_uri: String,
        price: Uint128,
    },
}

#[cw_serde]
enum Cw20Transfer {
    Transfer { recipient: String, amount: Uint128 },
    Send {
        contract: String,
        amount: Uint128,
        msg: Binary,
    },
}

/// Вложенное сообщение `Send` для реестра с расчётом в CW20 (BARTR).
#[cw_serde]
enum RegistryHook {
    SubmitJob {
        prompt_hash: String,
        prompt_uri: String,
        price: Uint128,
    },
}

#[cw_serde]
enum CollectionQuery {
    OwnerOf {
        token_id: String,
        include_expired: Option<bool>,
    },
    AllOperators {
        owner: String,
        include_expired: Option<bool>,
        start_after: Option<String>,
        limit: Option<u32>,
    },
}

#[derive(serde::Deserialize)]
struct CollectionOwner {
    owner: String,
    approvals: Vec<Grant>,
}

#[derive(serde::Deserialize)]
struct CollectionOperators {
    operators: Vec<Grant>,
}

/// Поля разрешения не нужны: важно только, есть ли оно.
#[derive(serde::Deserialize)]
struct Grant {}

/// Состояние сейфа с учётом коллекции.
pub(crate) struct Resolved {
    pub account: Account,
    /// Владелец в коллекции не тот, что записан в сейфе: продажа или
    /// перевод. Рабочий ключ прежнего владельца уже снят.
    pub changed: bool,
    /// На токен выдан `approve` или у владельца есть оператор: агент
    /// выставлен на стороннем рынке, и сейф заморожен.
    pub frozen: bool,
}

/// В режиме коллекции владелец — держатель NFT, а не записанный адрес.
/// Смена держателя снимает рабочий ключ: ключ выдавал прежний владелец.
pub(crate) fn resolve(deps: Deps, env: &Env, mut account: Account) -> StdResult<Resolved> {
    let Some(collection) = account.collection.clone() else {
        return Ok(Resolved {
            account,
            changed: false,
            frozen: false,
        });
    };
    let token: CollectionOwner = deps.querier.query_wasm_smart(
        &collection,
        &CollectionQuery::OwnerOf {
            token_id: env.contract.address.to_string(),
            include_expired: Some(false),
        },
    )?;
    let operators: CollectionOperators = deps.querier.query_wasm_smart(
        &collection,
        &CollectionQuery::AllOperators {
            owner: token.owner.clone(),
            include_expired: Some(false),
            start_after: None,
            limit: Some(1),
        },
    )?;
    let holder = deps.api.addr_validate(&token.owner)?;
    let changed = holder != account.owner;
    if changed {
        account.owner = holder;
        account.runtime = None;
        account.ownership_epoch = account
            .ownership_epoch
            .checked_add(1)
            .ok_or_else(|| bad("ownership epoch overflow"))?;
    }
    Ok(Resolved {
        account,
        changed,
        frozen: !token.approvals.is_empty() || !operators.operators.is_empty(),
    })
}

fn bad(message: &str) -> StdError {
    StdError::generic_err(message)
}

fn check_token(token_id: &str) -> StdResult<()> {
    if token_id == TOKEN_ID {
        Ok(())
    } else {
        Err(StdError::not_found("token"))
    }
}

pub(crate) fn runtime_authorized(account: &Account, addr: &Addr, seconds: u64) -> bool {
    account
        .runtime
        .as_ref()
        .is_some_and(|key| &key.address == addr && seconds < key.expires_at)
}

#[entry_point]
pub fn instantiate(
    deps: DepsMut,
    env: Env,
    info: MessageInfo,
    msg: InstantiateMsg,
) -> StdResult<Response> {
    let registry = deps.api.addr_validate(&msg.registry)?;
    let owner = match msg.owner {
        Some(owner) => deps.api.addr_validate(&owner)?,
        None => info.sender,
    };
    let collection = msg
        .collection
        .map(|addr| deps.api.addr_validate(&addr))
        .transpose()?;
    STATE.save(
        deps.storage,
        &Account {
            owner: owner.clone(),
            registry,
            runtime: None,
            ownership_epoch: 0,
            daily_limit: msg.daily_limit,
            spending_day: env.block.time.seconds() / DAY,
            spent: Uint128::zero(),
            collection,
        },
    )?;
    Ok(Response::new()
        .add_attribute("token_id", TOKEN_ID)
        .add_attribute("owner", owner))
}

#[entry_point]
pub fn execute(deps: DepsMut, env: Env, info: MessageInfo, msg: ExecuteMsg) -> StdResult<Response> {
    if !info.funds.is_empty() {
        return Err(bad("fund the account with a bank transfer"));
    }
    let resolved = resolve(deps.as_ref(), &env, STATE.load(deps.storage)?)?;
    if resolved.frozen {
        return Err(bad("agent is approved for sale: the account is frozen"));
    }
    let mut account = resolved.account;
    if resolved.changed {
        STATE.save(deps.storage, &account)?;
    }
    #[cfg(feature = "ica")]
    if let ExecuteMsg::Ica(action) = msg {
        return ica::execute(deps, &env, &info.sender, &account, action);
    }
    if let ExecuteMsg::Trade(action) = msg {
        return trade::execute(deps, &env, &info, &account, action);
    }
    if let ExecuteMsg::SubmitJob {
        prompt_hash,
        prompt_uri,
        price,
    } = msg
    {
        return submit_job(deps, env, info, account, prompt_hash, prompt_uri, price);
    }
    if info.sender != account.owner {
        return Err(bad("owner required"));
    }
    let response = match msg {
        ExecuteMsg::TransferNft {
            recipient,
            token_id,
        } => {
            check_token(&token_id)?;
            if account.collection.is_some() {
                return Err(bad("transfer the agent NFT in its collection"));
            }
            let recipient = deps.api.addr_validate(&recipient)?;
            if recipient == env.contract.address || recipient == account.owner {
                return Err(bad("invalid recipient"));
            }
            account.owner = recipient.clone();
            account.runtime = None;
            account.ownership_epoch = account
                .ownership_epoch
                .checked_add(1)
                .ok_or_else(|| bad("ownership epoch overflow"))?;
            Response::new()
                .add_attribute("action", "transfer_nft")
                .add_attribute("sender", info.sender)
                .add_attribute("recipient", recipient)
                .add_attribute("token_id", token_id)
        }
        ExecuteMsg::SetRuntime {
            address,
            expires_at,
        } => {
            if expires_at <= env.block.time.seconds() {
                return Err(bad("runtime expiration must be in the future"));
            }
            account.runtime = Some(Runtime {
                address: deps.api.addr_validate(&address)?,
                expires_at,
            });
            Response::new().add_attribute("action", "set_runtime")
        }
        ExecuteMsg::RevokeRuntime {} => {
            account.runtime = None;
            Response::new().add_attribute("action", "revoke_runtime")
        }
        ExecuteMsg::SetDailyLimit { amount } => {
            account.daily_limit = amount;
            Response::new().add_attribute("action", "set_daily_limit")
        }
        ExecuteMsg::CancelJob { job_id } => Response::new()
            .add_message(WasmMsg::Execute {
                contract_addr: account.registry.to_string(),
                msg: to_json_binary(&RegistryExecute::CancelJob { job_id })?,
                funds: vec![],
            })
            .add_attribute("action", "cancel_job"),
        ExecuteMsg::Withdraw { amount } => {
            if amount.is_zero() {
                return Err(bad("withdrawal must be positive"));
            }
            Response::new()
                .add_message(BankMsg::Send {
                    to_address: info.sender.into_string(),
                    amount: vec![coin(amount.u128(), DENOM)],
                })
                .add_attribute("action", "withdraw")
        }
        ExecuteMsg::WithdrawCw20 { token, amount } => {
            if amount.is_zero() {
                return Err(bad("withdrawal must be positive"));
            }
            let token = deps.api.addr_validate(&token)?;
            Response::new()
                .add_message(WasmMsg::Execute {
                    contract_addr: token.into_string(),
                    msg: to_json_binary(&Cw20Transfer::Transfer {
                        recipient: info.sender.into_string(),
                        amount,
                    })?,
                    funds: vec![],
                })
                .add_attribute("action", "withdraw_cw20")
        }
        ExecuteMsg::SubmitJob { .. } | ExecuteMsg::Trade(_) => unreachable!(),
        #[cfg(feature = "ica")]
        ExecuteMsg::Ica(_) => unreachable!(),
    };
    STATE.save(deps.storage, &account)?;
    Ok(response)
}

fn submit_job(
    deps: DepsMut,
    env: Env,
    info: MessageInfo,
    mut account: Account,
    prompt_hash: String,
    prompt_uri: String,
    price: Uint128,
) -> StdResult<Response> {
    if info.sender != account.owner
        && !runtime_authorized(&account, &info.sender, env.block.time.seconds())
    {
        return Err(bad("active runtime or owner required"));
    }
    if price.is_zero() {
        return Err(bad("job price must be positive"));
    }
    let config: RegistryConfig = deps
        .querier
        .query_wasm_smart(&account.registry, &RegistryQuery::Config {})?;
    // Дневной предел считается в единице реестра: uaxm или токен CW20.
    if matches!(config.settlement, Settlement::Native(ref denom) if denom != DENOM) {
        return Err(bad("registry must settle in uaxm or CW20"));
    }
    let fee = price
        .checked_mul(Uint128::from(config.verifier_fee_bps))?
        .checked_add(Uint128::new(9_999))?
        / Uint128::new(10_000);
    let total = price.checked_add(fee)?;
    let day = env.block.time.seconds() / DAY;
    if account.spending_day != day {
        account.spending_day = day;
        account.spent = Uint128::zero();
    }
    account.spent = account.spent.checked_add(total)?;
    if account.spent > account.daily_limit {
        return Err(bad("daily limit exceeded"));
    }
    STATE.save(deps.storage, &account)?;
    let registry = account.registry.into_string();
    let message = match config.settlement {
        Settlement::Native(_) => WasmMsg::Execute {
            contract_addr: registry,
            msg: to_json_binary(&RegistryExecute::SubmitJob {
                prompt_hash,
                prompt_uri,
                price,
            })?,
            funds: vec![coin(total.u128(), DENOM)],
        },
        // CW20 приходит в реестр только через Send: токен сам вызывает
        // Receive у реестра, и заказчиком задания становится этот аккаунт.
        Settlement::Cw20(token) => WasmMsg::Execute {
            contract_addr: token,
            msg: to_json_binary(&Cw20Transfer::Send {
                contract: registry,
                amount: total,
                msg: to_json_binary(&RegistryHook::SubmitJob {
                    prompt_hash,
                    prompt_uri,
                    price,
                })?,
            })?,
            funds: vec![],
        },
    };
    Ok(Response::new()
        .add_message(message)
        .add_attribute("action", "submit_job")
        .add_attribute("total", total))
}

#[entry_point]
pub fn query(deps: Deps, env: Env, msg: QueryMsg) -> StdResult<Binary> {
    let account = resolve(deps, &env, STATE.load(deps.storage)?)?.account;
    match msg {
        #[cfg(feature = "ica")]
        QueryMsg::IcaPolicy {} => to_json_binary(&ica::query(deps)?),
        QueryMsg::OwnerOf { token_id, .. } => {
            check_token(&token_id)?;
            to_json_binary(&OwnerOfResponse {
                owner: account.owner,
                approvals: vec![],
            })
        }
        QueryMsg::Account {} => to_json_binary(&account),
        QueryMsg::TradePolicy {} => trade::query(deps),
        QueryMsg::CanReadResult { address } => {
            let address = deps.api.addr_validate(&address)?;
            to_json_binary(
                &(account.owner == address
                    || runtime_authorized(&account, &address, env.block.time.seconds())),
            )
        }
    }
}

#[cfg(test)]
mod tests;
