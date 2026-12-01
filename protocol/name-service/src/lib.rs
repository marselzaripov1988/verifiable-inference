use cosmwasm_schema::{cw_serde, QueryResponses};
use cosmwasm_std::{
    entry_point, to_json_binary, Addr, Binary, Deps, DepsMut, Env, MessageInfo, Response, StdError,
    StdResult,
};
use cw_storage_plus::Map;

const NAMES: Map<&str, Record> = Map::new("names");

#[cw_serde]
pub struct InstantiateMsg {}

#[cw_serde]
pub struct Endpoint {
    pub host: String,
    pub path: String,
}

#[cw_serde]
pub struct Record {
    pub owner: Addr,
    pub endpoint: Endpoint,
}

#[cw_serde]
pub enum ExecuteMsg {
    Register { name: String, endpoint: Endpoint },
    Update { name: String, endpoint: Endpoint },
    Transfer { name: String, recipient: String },
}

#[cw_serde]
#[derive(QueryResponses)]
pub enum QueryMsg {
    #[returns(Option<Record>)]
    Resolve { name: String },
}

fn valid_label(label: &str) -> bool {
    let bytes = label.as_bytes();
    let alphanumeric = |byte: &u8| byte.is_ascii_lowercase() || byte.is_ascii_digit();
    bytes.len() <= 63
        && bytes.first().is_some_and(alphanumeric)
        && bytes.last().is_some_and(alphanumeric)
        && bytes.iter().all(|byte| alphanumeric(byte) || *byte == b'-')
}

fn check_name(name: &str) -> StdResult<()> {
    if !valid_label(name) {
        return Err(StdError::generic_err("invalid name"));
    }
    Ok(())
}

fn check_endpoint(endpoint: &Endpoint) -> StdResult<()> {
    let Some((_, suffix)) = endpoint.host.rsplit_once('.') else {
        return Err(StdError::generic_err("invalid endpoint host"));
    };
    if endpoint.host.len() > 253
        || !suffix.bytes().any(|byte| byte.is_ascii_lowercase())
        || !endpoint.host.split('.').all(valid_label)
    {
        return Err(StdError::generic_err("invalid endpoint host"));
    }
    if endpoint.path.len() > 512
        || !endpoint.path.starts_with('/')
        || endpoint.path.starts_with("//")
        || !endpoint.path.bytes().all(|byte| {
            byte.is_ascii_alphanumeric() || matches!(byte, b'/' | b'-' | b'.' | b'_' | b'~')
        })
    {
        return Err(StdError::generic_err("invalid endpoint path"));
    }
    Ok(())
}

fn owned_record(deps: Deps, name: &str, sender: &Addr) -> StdResult<Record> {
    check_name(name)?;
    let record = NAMES.load(deps.storage, name)?;
    if &record.owner != sender {
        return Err(StdError::generic_err("name owner required"));
    }
    Ok(record)
}

#[entry_point]
pub fn instantiate(
    _deps: DepsMut,
    _env: Env,
    info: MessageInfo,
    _msg: InstantiateMsg,
) -> StdResult<Response> {
    reject_funds(&info)?;
    Ok(Response::new())
}

fn reject_funds(info: &MessageInfo) -> StdResult<()> {
    if !info.funds.is_empty() {
        return Err(StdError::generic_err("funds not accepted"));
    }
    Ok(())
}

#[entry_point]
pub fn execute(deps: DepsMut, env: Env, info: MessageInfo, msg: ExecuteMsg) -> StdResult<Response> {
    reject_funds(&info)?;
    let (name, record, action) = match msg {
        ExecuteMsg::Register { name, endpoint } => {
            check_name(&name)?;
            check_endpoint(&endpoint)?;
            if NAMES.has(deps.storage, &name) {
                return Err(StdError::generic_err("name already registered"));
            }
            (
                name,
                Record {
                    owner: info.sender,
                    endpoint,
                },
                "register",
            )
        }
        ExecuteMsg::Update { name, endpoint } => {
            let mut record = owned_record(deps.as_ref(), &name, &info.sender)?;
            check_endpoint(&endpoint)?;
            record.endpoint = endpoint;
            (name, record, "update")
        }
        ExecuteMsg::Transfer { name, recipient } => {
            let mut record = owned_record(deps.as_ref(), &name, &info.sender)?;
            let recipient = deps.api.addr_validate(&recipient)?;
            if recipient == env.contract.address || recipient == record.owner {
                return Err(StdError::generic_err("invalid recipient"));
            }
            record.owner = recipient;
            (name, record, "transfer")
        }
    };
    NAMES.save(deps.storage, &name, &record)?;
    Ok(Response::new()
        .add_attribute("action", action)
        .add_attribute("name", name)
        .add_attribute("owner", record.owner))
}

#[entry_point]
pub fn query(deps: Deps, _env: Env, msg: QueryMsg) -> StdResult<Binary> {
    let QueryMsg::Resolve { name } = msg;
    check_name(&name)?;
    to_json_binary(&NAMES.may_load(deps.storage, &name)?)
}

#[cfg(test)]
mod tests;
