//! Доменная зона на Axiome: имена вида `label.axm` и `sub.label.axm`.
//!
//! Имя второго уровня — токен CW721 (идентификатор токена — метка без
//! зоны), поэтому его можно выставить на NFT-маркетплейсе. Имя живёт до
//! `expires`, затем `grace` секунд продлить его может только прежний
//! владелец, после этого его может зарегистрировать любой.

use std::collections::BTreeMap;

use cosmwasm_schema::{cw_serde, QueryResponses};
use cosmwasm_std::{
    entry_point, to_json_binary, Addr, BankMsg, Binary, BlockInfo, Coin, Deps, DepsMut, Empty,
    Env, MessageInfo, Order, Response, StdError, StdResult, Timestamp, Uint128, WasmMsg,
};
use cw_storage_plus::{Bound, Item, Map};

pub const YEAR: u64 = 365 * 24 * 60 * 60;
const MAX_TEXTS: usize = 16;
const MAX_TEXT_KEY: usize = 32;
const MAX_TEXT_VALUE: usize = 256;
const DEFAULT_LIMIT: u32 = 30;
const MAX_LIMIT: u32 = 100;

const CONFIG: Item<Config> = Item::new("config");
const NEXT_GENERATION: Item<u64> = Item::new("generation");
const DOMAINS: Map<&str, Domain> = Map::new("domains");
const OWNED: Map<(&Addr, &str), Empty> = Map::new("owned");
const SUBDOMAINS: Map<(&str, &str), Subdomain> = Map::new("subdomains");
const OPERATORS: Map<(&Addr, &Addr), Expiration> = Map::new("operators");
const PRIMARY: Map<&Addr, String> = Map::new("primary");
const RESERVED: Map<&str, Empty> = Map::new("reserved");

// ---------------------------------------------------------------- типы

#[cw_serde]
pub struct Prices {
    /// Цена за год для меток из 1–3 символов.
    pub short: Uint128,
    /// Цена за год для меток из 4 символов.
    pub four: Uint128,
    /// Цена за год для меток из 5 и более символов.
    pub base: Uint128,
}

#[cw_serde]
pub struct Config {
    pub admin: Option<Addr>,
    pub zone: String,
    pub denom: String,
    pub treasury: Addr,
    pub prices: Prices,
    pub grace_seconds: u64,
    pub max_years: u64,
}

#[cw_serde]
pub struct Endpoint {
    pub host: String,
    pub path: String,
}

#[cw_serde]
#[derive(Default)]
pub struct Records {
    /// Кошелёк, на который указывает имя. Пусто — владелец имени.
    pub address: Option<Addr>,
    /// HTTPS-адрес сервиса (агента), куда шлюз перенаправляет браузер.
    pub endpoint: Option<Endpoint>,
    pub texts: BTreeMap<String, String>,
}

#[cw_serde]
pub struct Approval {
    pub spender: Addr,
    pub expires: Expiration,
}

#[cw_serde]
pub struct Domain {
    pub owner: Addr,
    pub expires: Timestamp,
    pub generation: u64,
    pub approvals: Vec<Approval>,
    pub records: Records,
}

#[cw_serde]
pub struct Subdomain {
    pub owner: Addr,
    /// Поддомен действует, пока поколение родителя не сменилось
    /// (новая регистрация или передача родителя).
    pub generation: u64,
    pub records: Records,
}

/// Совместимо по JSON с `cw_utils::Expiration`.
#[cw_serde]
pub enum Expiration {
    AtHeight(u64),
    AtTime(Timestamp),
    Never {},
}

impl Expiration {
    pub fn is_expired(&self, block: &BlockInfo) -> bool {
        match self {
            Expiration::AtHeight(height) => block.height >= *height,
            Expiration::AtTime(time) => block.time >= *time,
            Expiration::Never {} => false,
        }
    }
}

// ---------------------------------------------------------- сообщения

#[cw_serde]
pub struct InstantiateMsg {
    /// Администратор: цены, казна, резерв. `None` — без администратора.
    pub admin: Option<String>,
    pub zone: String,
    pub denom: String,
    pub treasury: String,
    pub prices: Prices,
    pub grace_seconds: u64,
    pub max_years: u64,
}

#[cw_serde]
pub struct RecordsInput {
    pub address: Option<String>,
    pub endpoint: Option<Endpoint>,
    #[serde(default)]
    pub texts: BTreeMap<String, String>,
}

#[cw_serde]
pub enum ExecuteMsg {
    /// Зарегистрировать свободное имя. Оплата — ровно цена за `years` лет.
    Register {
        name: String,
        years: u64,
        owner: Option<String>,
        records: Option<RecordsInput>,
    },
    /// Продлить имя. Платить может любой; в льготный период — только владелец.
    Renew { name: String, years: u64 },
    /// Заменить записи имени или поддомена.
    SetRecords { name: String, records: RecordsInput },
    /// Создать поддомен или сменить его владельца (записи при этом сбрасываются).
    SetSubdomain {
        parent: String,
        label: String,
        owner: String,
    },
    RemoveSubdomain { parent: String, label: String },
    /// Основное имя для обратного поиска «адрес → имя». `None` снимает его.
    SetPrimary { name: Option<String> },

    // CW721
    TransferNft {
        recipient: String,
        token_id: String,
    },
    SendNft {
        contract: String,
        token_id: String,
        msg: Binary,
    },
    Approve {
        spender: String,
        token_id: String,
        expires: Option<Expiration>,
    },
    Revoke {
        spender: String,
        token_id: String,
    },
    ApproveAll {
        operator: String,
        expires: Option<Expiration>,
    },
    RevokeAll { operator: String },

    // Администратор
    UpdateConfig {
        treasury: Option<String>,
        prices: Option<Prices>,
        grace_seconds: Option<u64>,
        max_years: Option<u64>,
    },
    UpdateAdmin { admin: Option<String> },
    Reserve { names: Vec<String> },
    Unreserve { names: Vec<String> },
}

#[cw_serde]
pub struct Cw721ReceiveMsg {
    pub sender: String,
    pub token_id: String,
    pub msg: Binary,
}

#[cw_serde]
enum ReceiverExecuteMsg {
    ReceiveNft(Cw721ReceiveMsg),
}

#[cw_serde]
#[derive(QueryResponses)]
pub enum QueryMsg {
    /// Действующие записи имени. `null` — имя свободно или истекло.
    #[returns(Option<Resolution>)]
    Resolve { name: String },
    #[returns(DomainInfo)]
    Domain { name: String },
    #[returns(Coin)]
    Price { name: String, years: u64 },
    /// Основное имя адреса, только если имя действует и указывает на этот адрес.
    #[returns(Option<String>)]
    Primary { address: String },
    #[returns(Vec<SubdomainInfo>)]
    Subdomains {
        parent: String,
        start_after: Option<String>,
        limit: Option<u32>,
    },
    #[returns(Config)]
    Config {},

    // CW721
    #[returns(OwnerOfResponse)]
    OwnerOf {
        token_id: String,
        include_expired: Option<bool>,
    },
    #[returns(ApprovalResponse)]
    Approval {
        token_id: String,
        spender: String,
        include_expired: Option<bool>,
    },
    #[returns(ApprovalsResponse)]
    Approvals {
        token_id: String,
        include_expired: Option<bool>,
    },
    #[returns(OperatorResponse)]
    Operator {
        owner: String,
        operator: String,
        include_expired: Option<bool>,
    },
    #[returns(OperatorsResponse)]
    AllOperators {
        owner: String,
        include_expired: Option<bool>,
        start_after: Option<String>,
        limit: Option<u32>,
    },
    #[returns(NumTokensResponse)]
    NumTokens {},
    #[returns(ContractInfoResponse)]
    ContractInfo {},
    #[returns(NftInfoResponse)]
    NftInfo { token_id: String },
    #[returns(AllNftInfoResponse)]
    AllNftInfo {
        token_id: String,
        include_expired: Option<bool>,
    },
    #[returns(TokensResponse)]
    Tokens {
        owner: String,
        start_after: Option<String>,
        limit: Option<u32>,
    },
    #[returns(TokensResponse)]
    AllTokens {
        start_after: Option<String>,
        limit: Option<u32>,
    },
    #[returns(MinterResponse)]
    Minter {},
}

#[cw_serde]
pub struct Resolution {
    pub name: String,
    pub owner: Addr,
    pub address: Addr,
    pub endpoint: Option<Endpoint>,
    pub texts: BTreeMap<String, String>,
    pub expires: Timestamp,
}

#[cw_serde]
pub enum DomainState {
    Available,
    Reserved,
    Active,
    Grace,
}

#[cw_serde]
pub struct DomainInfo {
    pub name: String,
    pub state: DomainState,
    pub owner: Option<Addr>,
    pub expires: Option<Timestamp>,
}

#[cw_serde]
pub struct SubdomainInfo {
    pub name: String,
    pub owner: Addr,
    pub records: Records,
}

#[cw_serde]
pub struct OwnerOfResponse {
    pub owner: String,
    pub approvals: Vec<Approval>,
}

#[cw_serde]
pub struct ApprovalResponse {
    pub approval: Approval,
}

#[cw_serde]
pub struct ApprovalsResponse {
    pub approvals: Vec<Approval>,
}

#[cw_serde]
pub struct OperatorResponse {
    pub approval: Approval,
}

#[cw_serde]
pub struct OperatorsResponse {
    pub operators: Vec<Approval>,
}

#[cw_serde]
pub struct NumTokensResponse {
    pub count: u64,
}

#[cw_serde]
pub struct ContractInfoResponse {
    pub name: String,
    pub symbol: String,
}

#[cw_serde]
pub struct NftExtension {
    pub name: String,
    pub description: String,
    pub expires: Timestamp,
}

#[cw_serde]
pub struct NftInfoResponse {
    pub token_uri: Option<String>,
    pub extension: NftExtension,
}

#[cw_serde]
pub struct AllNftInfoResponse {
    pub access: OwnerOfResponse,
    pub info: NftInfoResponse,
}

#[cw_serde]
pub struct TokensResponse {
    pub tokens: Vec<String>,
}

#[cw_serde]
pub struct MinterResponse {
    pub minter: Option<String>,
}

// ---------------------------------------------------------- проверки

fn err(message: &str) -> StdError {
    StdError::generic_err(message)
}

fn valid_label(label: &str) -> bool {
    let bytes = label.as_bytes();
    let alphanumeric = |byte: &u8| byte.is_ascii_lowercase() || byte.is_ascii_digit();
    bytes.len() <= 63
        && bytes.first().is_some_and(alphanumeric)
        && bytes.last().is_some_and(alphanumeric)
        && bytes.iter().all(|byte| alphanumeric(byte) || *byte == b'-')
}

/// Метка имени в зоне: как метка DNS, но без punycode (`xn--`) и двойных дефисов
/// на 3–4 позиции, чтобы не было двойников в браузере.
fn check_label(label: &str) -> StdResult<()> {
    if !valid_label(label) || label.get(2..4) == Some("--") {
        return Err(err("invalid name"));
    }
    Ok(())
}

/// Разбирает `label`, `label.zone`, `sub.label`, `sub.label.zone`.
/// Возвращает (метка второго уровня, поддомен).
fn parse_name<'a>(config: &Config, name: &'a str) -> StdResult<(&'a str, Option<&'a str>)> {
    let bare = name
        .strip_suffix(config.zone.as_str())
        .and_then(|rest| rest.strip_suffix('.'))
        .unwrap_or(name);
    let mut labels = bare.rsplit('.');
    let label = labels.next().unwrap_or_default();
    let sub = labels.next();
    if labels.next().is_some() {
        return Err(err("only two levels below the zone"));
    }
    check_label(label)?;
    if let Some(sub) = sub {
        check_label(sub)?;
    }
    Ok((label, sub))
}

fn full_name(config: &Config, label: &str, sub: Option<&str>) -> String {
    match sub {
        Some(sub) => format!("{sub}.{label}.{}", config.zone),
        None => format!("{label}.{}", config.zone),
    }
}

fn check_endpoint(endpoint: &Endpoint) -> StdResult<()> {
    let Some((_, suffix)) = endpoint.host.rsplit_once('.') else {
        return Err(err("invalid endpoint host"));
    };
    if endpoint.host.len() > 253
        || !suffix.bytes().any(|byte| byte.is_ascii_lowercase())
        || !endpoint.host.split('.').all(valid_label)
    {
        return Err(err("invalid endpoint host"));
    }
    if endpoint.path.len() > 512
        || !endpoint.path.starts_with('/')
        || endpoint.path.starts_with("//")
        || !endpoint.path.bytes().all(|byte| {
            byte.is_ascii_alphanumeric() || matches!(byte, b'/' | b'-' | b'.' | b'_' | b'~')
        })
    {
        return Err(err("invalid endpoint path"));
    }
    Ok(())
}

fn check_records(deps: Deps, input: RecordsInput) -> StdResult<Records> {
    if let Some(endpoint) = &input.endpoint {
        check_endpoint(endpoint)?;
    }
    if input.texts.len() > MAX_TEXTS {
        return Err(err("too many text records"));
    }
    for (key, value) in &input.texts {
        let key_ok = !key.is_empty()
            && key.len() <= MAX_TEXT_KEY
            && key
                .bytes()
                .all(|b| b.is_ascii_lowercase() || b.is_ascii_digit() || matches!(b, b'-' | b'.' | b'_'));
        // Значение — печатный текст без управляющих символов.
        let value_ok = value.len() <= MAX_TEXT_VALUE && !value.chars().any(char::is_control);
        if !key_ok || !value_ok {
            return Err(err("invalid text record"));
        }
    }
    let address = input
        .address
        .map(|address| deps.api.addr_validate(&address))
        .transpose()?;
    Ok(Records {
        address,
        endpoint: input.endpoint,
        texts: input.texts,
    })
}

fn check_zone(zone: &str) -> StdResult<()> {
    if !valid_label(zone) || zone.bytes().all(|b| b.is_ascii_digit()) {
        return Err(err("invalid zone"));
    }
    Ok(())
}

fn check_years(config: &Config, years: u64) -> StdResult<()> {
    if years == 0 || years > config.max_years {
        return Err(err("invalid number of years"));
    }
    Ok(())
}

fn price(config: &Config, label: &str, years: u64) -> StdResult<Coin> {
    let per_year = match label.len() {
        0..=3 => config.prices.short,
        4 => config.prices.four,
        _ => config.prices.base,
    };
    Ok(Coin {
        denom: config.denom.clone(),
        amount: per_year.checked_mul(Uint128::from(years))?,
    })
}

/// Принимает ровно одну монету на ровно нужную сумму; при нулевой цене — без монет.
fn take_payment(config: &Config, info: &MessageInfo, due: &Coin) -> StdResult<Vec<BankMsg>> {
    if due.amount.is_zero() {
        if !info.funds.is_empty() {
            return Err(err("funds not accepted"));
        }
        return Ok(vec![]);
    }
    if info.funds.len() != 1 || info.funds[0] != *due {
        return Err(StdError::generic_err(format!("payment of exactly {due} required")));
    }
    Ok(vec![BankMsg::Send {
        to_address: config.treasury.to_string(),
        amount: vec![due.clone()],
    }])
}

fn reject_funds(info: &MessageInfo) -> StdResult<()> {
    if !info.funds.is_empty() {
        return Err(err("funds not accepted"));
    }
    Ok(())
}

fn state(config: &Config, domain: &Domain, now: Timestamp) -> DomainState {
    if now < domain.expires {
        DomainState::Active
    } else if now < domain.expires.plus_seconds(config.grace_seconds) {
        DomainState::Grace
    } else {
        DomainState::Available
    }
}

fn active_domain(deps: Deps, env: &Env, config: &Config, label: &str) -> StdResult<Domain> {
    match DOMAINS.may_load(deps.storage, label)? {
        Some(domain) if state(config, &domain, env.block.time) == DomainState::Active => Ok(domain),
        Some(_) => Err(err("name expired")),
        None => Err(err("name not registered")),
    }
}

fn next_generation(deps: &mut DepsMut) -> StdResult<u64> {
    let generation = NEXT_GENERATION.may_load(deps.storage)?.unwrap_or(1);
    NEXT_GENERATION.save(deps.storage, &(generation + 1))?;
    Ok(generation)
}

fn admin(deps: Deps, info: &MessageInfo) -> StdResult<Config> {
    let config = CONFIG.load(deps.storage)?;
    if config.admin.as_ref() != Some(&info.sender) {
        return Err(err("admin required"));
    }
    Ok(config)
}

// ------------------------------------------------------------ вход

#[entry_point]
pub fn instantiate(
    deps: DepsMut,
    _env: Env,
    info: MessageInfo,
    msg: InstantiateMsg,
) -> StdResult<Response> {
    reject_funds(&info)?;
    check_zone(&msg.zone)?;
    if msg.denom.is_empty() {
        return Err(err("invalid denom"));
    }
    let config = Config {
        admin: msg.admin.map(|a| deps.api.addr_validate(&a)).transpose()?,
        zone: msg.zone,
        denom: msg.denom,
        treasury: deps.api.addr_validate(&msg.treasury)?,
        prices: msg.prices,
        grace_seconds: msg.grace_seconds,
        max_years: msg.max_years,
    };
    if config.max_years == 0 {
        return Err(err("invalid number of years"));
    }
    CONFIG.save(deps.storage, &config)?;
    Ok(Response::new()
        .add_attribute("action", "instantiate")
        .add_attribute("zone", config.zone))
}

#[entry_point]
pub fn execute(deps: DepsMut, env: Env, info: MessageInfo, msg: ExecuteMsg) -> StdResult<Response> {
    match msg {
        ExecuteMsg::Register {
            name,
            years,
            owner,
            records,
        } => register(deps, env, info, name, years, owner, records),
        ExecuteMsg::Renew { name, years } => renew(deps, env, info, name, years),
        ExecuteMsg::SetRecords { name, records } => set_records(deps, env, info, name, records),
        ExecuteMsg::SetSubdomain {
            parent,
            label,
            owner,
        } => set_subdomain(deps, env, info, parent, label, owner),
        ExecuteMsg::RemoveSubdomain { parent, label } => {
            remove_subdomain(deps, env, info, parent, label)
        }
        ExecuteMsg::SetPrimary { name } => set_primary(deps, env, info, name),
        ExecuteMsg::TransferNft {
            recipient,
            token_id,
        } => {
            reject_funds(&info)?;
            let recipient = deps.api.addr_validate(&recipient)?;
            transfer(deps, &env, &info, &token_id, &recipient)?;
            Ok(Response::new()
                .add_attribute("action", "transfer_nft")
                .add_attribute("token_id", token_id)
                .add_attribute("recipient", recipient))
        }
        ExecuteMsg::SendNft {
            contract,
            token_id,
            msg,
        } => {
            reject_funds(&info)?;
            let contract = deps.api.addr_validate(&contract)?;
            transfer(deps, &env, &info, &token_id, &contract)?;
            let receive = ReceiverExecuteMsg::ReceiveNft(Cw721ReceiveMsg {
                sender: info.sender.to_string(),
                token_id: token_id.clone(),
                msg,
            });
            Ok(Response::new()
                .add_message(WasmMsg::Execute {
                    contract_addr: contract.to_string(),
                    msg: to_json_binary(&receive)?,
                    funds: vec![],
                })
                .add_attribute("action", "send_nft")
                .add_attribute("token_id", token_id)
                .add_attribute("recipient", contract))
        }
        ExecuteMsg::Approve {
            spender,
            token_id,
            expires,
        } => approve(deps, env, info, spender, token_id, expires, true),
        ExecuteMsg::Revoke { spender, token_id } => {
            approve(deps, env, info, spender, token_id, None, false)
        }
        ExecuteMsg::ApproveAll { operator, expires } => {
            reject_funds(&info)?;
            let operator = deps.api.addr_validate(&operator)?;
            let expires = expires.unwrap_or(Expiration::Never {});
            if expires.is_expired(&env.block) {
                return Err(err("expiration already passed"));
            }
            OPERATORS.save(deps.storage, (&info.sender, &operator), &expires)?;
            Ok(Response::new()
                .add_attribute("action", "approve_all")
                .add_attribute("operator", operator))
        }
        ExecuteMsg::RevokeAll { operator } => {
            reject_funds(&info)?;
            let operator = deps.api.addr_validate(&operator)?;
            OPERATORS.remove(deps.storage, (&info.sender, &operator));
            Ok(Response::new()
                .add_attribute("action", "revoke_all")
                .add_attribute("operator", operator))
        }
        ExecuteMsg::UpdateConfig {
            treasury,
            prices,
            grace_seconds,
            max_years,
        } => {
            reject_funds(&info)?;
            let mut config = admin(deps.as_ref(), &info)?;
            if let Some(treasury) = treasury {
                config.treasury = deps.api.addr_validate(&treasury)?;
            }
            if let Some(prices) = prices {
                config.prices = prices;
            }
            if let Some(grace) = grace_seconds {
                config.grace_seconds = grace;
            }
            if let Some(max_years) = max_years {
                if max_years == 0 {
                    return Err(err("invalid number of years"));
                }
                config.max_years = max_years;
            }
            CONFIG.save(deps.storage, &config)?;
            Ok(Response::new().add_attribute("action", "update_config"))
        }
        ExecuteMsg::UpdateAdmin { admin: new_admin } => {
            reject_funds(&info)?;
            let mut config = admin(deps.as_ref(), &info)?;
            config.admin = new_admin.map(|a| deps.api.addr_validate(&a)).transpose()?;
            CONFIG.save(deps.storage, &config)?;
            Ok(Response::new().add_attribute("action", "update_admin"))
        }
        ExecuteMsg::Reserve { names } | ExecuteMsg::Unreserve { names }
            if names.len() > MAX_LIMIT as usize =>
        {
            Err(err("too many names"))
        }
        ExecuteMsg::Reserve { names } => {
            reject_funds(&info)?;
            admin(deps.as_ref(), &info)?;
            for name in &names {
                check_label(name)?;
                RESERVED.save(deps.storage, name, &Empty {})?;
            }
            Ok(Response::new().add_attribute("action", "reserve"))
        }
        ExecuteMsg::Unreserve { names } => {
            reject_funds(&info)?;
            admin(deps.as_ref(), &info)?;
            for name in &names {
                RESERVED.remove(deps.storage, name);
            }
            Ok(Response::new().add_attribute("action", "unreserve"))
        }
    }
}

fn register(
    mut deps: DepsMut,
    env: Env,
    info: MessageInfo,
    name: String,
    years: u64,
    owner: Option<String>,
    records: Option<RecordsInput>,
) -> StdResult<Response> {
    let config = CONFIG.load(deps.storage)?;
    let (label, sub) = parse_name(&config, &name)?;
    if sub.is_some() {
        return Err(err("use set_subdomain for subdomains"));
    }
    check_years(&config, years)?;
    let is_admin = config.admin.as_ref() == Some(&info.sender);
    if RESERVED.has(deps.storage, label) && !is_admin {
        return Err(err("name reserved"));
    }
    if let Some(old) = DOMAINS.may_load(deps.storage, label)? {
        if state(&config, &old, env.block.time) != DomainState::Available {
            return Err(err("name already registered"));
        }
        OWNED.remove(deps.storage, (&old.owner, label));
    }
    let due = price(&config, label, years)?;
    let payment = take_payment(&config, &info, &due)?;
    let owner = match owner {
        Some(owner) => deps.api.addr_validate(&owner)?,
        None => info.sender,
    };
    let records = match records {
        Some(records) => check_records(deps.as_ref(), records)?,
        None => Records::default(),
    };
    let domain = Domain {
        owner: owner.clone(),
        expires: env.block.time.plus_seconds(years * YEAR),
        generation: next_generation(&mut deps)?,
        approvals: vec![],
        records,
    };
    DOMAINS.save(deps.storage, label, &domain)?;
    OWNED.save(deps.storage, (&owner, label), &Empty {})?;
    Ok(Response::new()
        .add_messages(payment)
        .add_attribute("action", "register")
        .add_attribute("name", full_name(&config, label, None))
        .add_attribute("owner", owner)
        .add_attribute("expires", domain.expires.seconds().to_string()))
}

fn renew(deps: DepsMut, env: Env, info: MessageInfo, name: String, years: u64) -> StdResult<Response> {
    let config = CONFIG.load(deps.storage)?;
    let (label, sub) = parse_name(&config, &name)?;
    if sub.is_some() {
        return Err(err("subdomains follow their parent"));
    }
    check_years(&config, years)?;
    let mut domain = DOMAINS
        .may_load(deps.storage, label)?
        .ok_or_else(|| err("name not registered"))?;
    match state(&config, &domain, env.block.time) {
        DomainState::Active => {}
        DomainState::Grace if domain.owner == info.sender => {}
        DomainState::Grace => return Err(err("only the owner can renew during grace")),
        _ => return Err(err("name expired")),
    }
    domain.expires = domain.expires.plus_seconds(years * YEAR);
    if domain.expires > env.block.time.plus_seconds(config.max_years * YEAR) {
        return Err(err("cannot renew beyond max_years from now"));
    }
    let payment = take_payment(&config, &info, &price(&config, label, years)?)?;
    DOMAINS.save(deps.storage, label, &domain)?;
    Ok(Response::new()
        .add_messages(payment)
        .add_attribute("action", "renew")
        .add_attribute("name", full_name(&config, label, None))
        .add_attribute("expires", domain.expires.seconds().to_string()))
}

fn set_records(
    deps: DepsMut,
    env: Env,
    info: MessageInfo,
    name: String,
    input: RecordsInput,
) -> StdResult<Response> {
    reject_funds(&info)?;
    let config = CONFIG.load(deps.storage)?;
    let (label, sub) = parse_name(&config, &name)?;
    let records = check_records(deps.as_ref(), input)?;
    let mut domain = active_domain(deps.as_ref(), &env, &config, label)?;
    match sub {
        None => {
            if domain.owner != info.sender {
                return Err(err("name owner required"));
            }
            domain.records = records;
            DOMAINS.save(deps.storage, label, &domain)?;
        }
        Some(sub) => {
            let mut subdomain = SUBDOMAINS
                .may_load(deps.storage, (label, sub))?
                .filter(|s| s.generation == domain.generation)
                .ok_or_else(|| err("subdomain not found"))?;
            if subdomain.owner != info.sender && domain.owner != info.sender {
                return Err(err("name owner required"));
            }
            subdomain.records = records;
            SUBDOMAINS.save(deps.storage, (label, sub), &subdomain)?;
        }
    }
    Ok(Response::new()
        .add_attribute("action", "set_records")
        .add_attribute("name", full_name(&config, label, sub)))
}

fn set_subdomain(
    deps: DepsMut,
    env: Env,
    info: MessageInfo,
    parent: String,
    sub: String,
    owner: String,
) -> StdResult<Response> {
    reject_funds(&info)?;
    let config = CONFIG.load(deps.storage)?;
    let (label, nested) = parse_name(&config, &parent)?;
    if nested.is_some() {
        return Err(err("only two levels below the zone"));
    }
    check_label(&sub)?;
    let domain = active_domain(deps.as_ref(), &env, &config, label)?;
    if domain.owner != info.sender {
        return Err(err("name owner required"));
    }
    let owner = deps.api.addr_validate(&owner)?;
    let previous = SUBDOMAINS
        .may_load(deps.storage, (label, &sub))?
        .filter(|s| s.generation == domain.generation);
    // Записи сохраняются, только если владелец поддомена не меняется.
    let records = match previous {
        Some(previous) if previous.owner == owner => previous.records,
        _ => Records::default(),
    };
    SUBDOMAINS.save(
        deps.storage,
        (label, &sub),
        &Subdomain {
            owner: owner.clone(),
            generation: domain.generation,
            records,
        },
    )?;
    Ok(Response::new()
        .add_attribute("action", "set_subdomain")
        .add_attribute("name", full_name(&config, label, Some(&sub)))
        .add_attribute("owner", owner))
}

fn remove_subdomain(
    deps: DepsMut,
    env: Env,
    info: MessageInfo,
    parent: String,
    sub: String,
) -> StdResult<Response> {
    reject_funds(&info)?;
    let config = CONFIG.load(deps.storage)?;
    let (label, _) = parse_name(&config, &parent)?;
    check_label(&sub)?;
    let domain = active_domain(deps.as_ref(), &env, &config, label)?;
    if domain.owner != info.sender {
        return Err(err("name owner required"));
    }
    SUBDOMAINS.remove(deps.storage, (label, &sub));
    Ok(Response::new()
        .add_attribute("action", "remove_subdomain")
        .add_attribute("name", full_name(&config, label, Some(&sub))))
}

fn set_primary(deps: DepsMut, env: Env, info: MessageInfo, name: Option<String>) -> StdResult<Response> {
    reject_funds(&info)?;
    let Some(name) = name else {
        PRIMARY.remove(deps.storage, &info.sender);
        return Ok(Response::new().add_attribute("action", "clear_primary"));
    };
    let config = CONFIG.load(deps.storage)?;
    let (label, sub) = parse_name(&config, &name)?;
    let full = full_name(&config, label, sub);
    match resolve(deps.as_ref(), &env, &config, label, sub)? {
        Some(resolution) if resolution.address == info.sender => {}
        _ => return Err(err("name must resolve to the sender")),
    }
    PRIMARY.save(deps.storage, &info.sender, &full)?;
    Ok(Response::new()
        .add_attribute("action", "set_primary")
        .add_attribute("name", full))
}

fn can_operate(deps: Deps, env: &Env, owner: &Addr, sender: &Addr) -> StdResult<bool> {
    if owner == sender {
        return Ok(true);
    }
    Ok(OPERATORS
        .may_load(deps.storage, (owner, sender))?
        .is_some_and(|e| !e.is_expired(&env.block)))
}

fn transfer(
    mut deps: DepsMut,
    env: &Env,
    info: &MessageInfo,
    token_id: &str,
    recipient: &Addr,
) -> StdResult<()> {
    let config = CONFIG.load(deps.storage)?;
    check_label(token_id)?;
    let mut domain = active_domain(deps.as_ref(), env, &config, token_id)?;
    let approved = domain
        .approvals
        .iter()
        .any(|a| a.spender == info.sender && !a.expires.is_expired(&env.block));
    if !approved && !can_operate(deps.as_ref(), env, &domain.owner, &info.sender)? {
        return Err(err("not authorized to transfer"));
    }
    if *recipient == env.contract.address {
        return Err(err("invalid recipient"));
    }
    OWNED.remove(deps.storage, (&domain.owner, token_id));
    domain.owner = recipient.clone();
    domain.approvals.clear();
    // Покупателю не должен достаться кошелёк продавца в записи и чужие поддомены.
    domain.records.address = None;
    domain.generation = next_generation(&mut deps)?;
    DOMAINS.save(deps.storage, token_id, &domain)?;
    OWNED.save(deps.storage, (recipient, token_id), &Empty {})?;
    Ok(())
}

fn approve(
    deps: DepsMut,
    env: Env,
    info: MessageInfo,
    spender: String,
    token_id: String,
    expires: Option<Expiration>,
    add: bool,
) -> StdResult<Response> {
    reject_funds(&info)?;
    let config = CONFIG.load(deps.storage)?;
    check_label(&token_id)?;
    let mut domain = active_domain(deps.as_ref(), &env, &config, &token_id)?;
    if !can_operate(deps.as_ref(), &env, &domain.owner, &info.sender)? {
        return Err(err("not authorized to approve"));
    }
    let spender = deps.api.addr_validate(&spender)?;
    domain.approvals.retain(|a| a.spender != spender);
    if add {
        let expires = expires.unwrap_or(Expiration::Never {});
        if expires.is_expired(&env.block) {
            return Err(err("expiration already passed"));
        }
        domain.approvals.push(Approval {
            spender: spender.clone(),
            expires,
        });
    }
    DOMAINS.save(deps.storage, &token_id, &domain)?;
    Ok(Response::new()
        .add_attribute("action", if add { "approve" } else { "revoke" })
        .add_attribute("token_id", token_id)
        .add_attribute("spender", spender))
}

// ----------------------------------------------------------- запросы

fn resolve(
    deps: Deps,
    env: &Env,
    config: &Config,
    label: &str,
    sub: Option<&str>,
) -> StdResult<Option<Resolution>> {
    let Some(domain) = DOMAINS.may_load(deps.storage, label)? else {
        return Ok(None);
    };
    if state(config, &domain, env.block.time) != DomainState::Active {
        return Ok(None);
    }
    let (owner, records) = match sub {
        None => (domain.owner, domain.records),
        Some(sub) => match SUBDOMAINS.may_load(deps.storage, (label, sub))? {
            Some(s) if s.generation == domain.generation => (s.owner, s.records),
            _ => return Ok(None),
        },
    };
    Ok(Some(Resolution {
        name: full_name(config, label, sub),
        address: records.address.unwrap_or_else(|| owner.clone()),
        owner,
        endpoint: records.endpoint,
        texts: records.texts,
        expires: domain.expires,
    }))
}

fn owner_of(
    deps: Deps,
    env: &Env,
    config: &Config,
    token_id: &str,
    include_expired: bool,
) -> StdResult<(Domain, OwnerOfResponse)> {
    check_label(token_id)?;
    let domain = active_domain(deps, env, config, token_id)?;
    let approvals = domain
        .approvals
        .iter()
        .filter(|a| include_expired || !a.expires.is_expired(&env.block))
        .cloned()
        .collect();
    let response = OwnerOfResponse {
        owner: domain.owner.to_string(),
        approvals,
    };
    Ok((domain, response))
}

fn nft_info(config: &Config, label: &str, domain: &Domain) -> NftInfoResponse {
    let name = full_name(config, label, None);
    NftInfoResponse {
        token_uri: None,
        extension: NftExtension {
            description: format!("Имя {name} в доменной зоне .{} на Axiome", config.zone),
            name,
            expires: domain.expires,
        },
    }
}

fn page_limit(limit: Option<u32>) -> usize {
    limit.unwrap_or(DEFAULT_LIMIT).min(MAX_LIMIT) as usize
}

#[entry_point]
pub fn query(deps: Deps, env: Env, msg: QueryMsg) -> StdResult<Binary> {
    let config = CONFIG.load(deps.storage)?;
    match msg {
        QueryMsg::Resolve { name } => {
            let (label, sub) = parse_name(&config, &name)?;
            to_json_binary(&resolve(deps, &env, &config, label, sub)?)
        }
        QueryMsg::Domain { name } => {
            let (label, sub) = parse_name(&config, &name)?;
            if sub.is_some() {
                return Err(err("use resolve for subdomains"));
            }
            let domain = DOMAINS.may_load(deps.storage, label)?;
            let mut info = DomainInfo {
                name: full_name(&config, label, None),
                state: DomainState::Available,
                owner: None,
                expires: None,
            };
            if let Some(domain) = domain {
                info.state = state(&config, &domain, env.block.time);
                if info.state != DomainState::Available {
                    info.owner = Some(domain.owner);
                    info.expires = Some(domain.expires);
                }
            }
            if info.state == DomainState::Available && RESERVED.has(deps.storage, label) {
                info.state = DomainState::Reserved;
            }
            to_json_binary(&info)
        }
        QueryMsg::Price { name, years } => {
            let (label, sub) = parse_name(&config, &name)?;
            if sub.is_some() {
                return Err(err("subdomains are free"));
            }
            check_years(&config, years)?;
            to_json_binary(&price(&config, label, years)?)
        }
        QueryMsg::Primary { address } => {
            let address = deps.api.addr_validate(&address)?;
            let primary = match PRIMARY.may_load(deps.storage, &address)? {
                Some(name) => {
                    let (label, sub) = parse_name(&config, &name)?;
                    resolve(deps, &env, &config, label, sub)?
                        .filter(|r| r.address == address)
                        .map(|r| r.name)
                }
                None => None,
            };
            to_json_binary(&primary)
        }
        QueryMsg::Subdomains {
            parent,
            start_after,
            limit,
        } => {
            let (label, _) = parse_name(&config, &parent)?;
            let domain = active_domain(deps, &env, &config, label)?;
            let start = start_after.as_deref().map(Bound::exclusive);
            let subs = SUBDOMAINS
                .prefix(label)
                .range(deps.storage, start, None, Order::Ascending)
                .filter(|item| item.as_ref().map_or(true, |(_, s)| s.generation == domain.generation))
                .take(page_limit(limit))
                .map(|item| {
                    item.map(|(sub, s)| SubdomainInfo {
                        name: full_name(&config, label, Some(&sub)),
                        owner: s.owner,
                        records: s.records,
                    })
                })
                .collect::<StdResult<Vec<_>>>()?;
            to_json_binary(&subs)
        }
        QueryMsg::Config {} => to_json_binary(&config),
        QueryMsg::OwnerOf {
            token_id,
            include_expired,
        } => to_json_binary(&owner_of(deps, &env, &config, &token_id, include_expired.unwrap_or(false))?.1),
        QueryMsg::Approval {
            token_id,
            spender,
            include_expired,
        } => {
            let (_, owner) = owner_of(deps, &env, &config, &token_id, include_expired.unwrap_or(false))?;
            let approval = owner
                .approvals
                .into_iter()
                .find(|a| a.spender == spender)
                .ok_or_else(|| err("approval not found"))?;
            to_json_binary(&ApprovalResponse { approval })
        }
        QueryMsg::Approvals {
            token_id,
            include_expired,
        } => {
            let (_, owner) = owner_of(deps, &env, &config, &token_id, include_expired.unwrap_or(false))?;
            to_json_binary(&ApprovalsResponse {
                approvals: owner.approvals,
            })
        }
        QueryMsg::Operator {
            owner,
            operator,
            include_expired,
        } => {
            let owner = deps.api.addr_validate(&owner)?;
            let operator = deps.api.addr_validate(&operator)?;
            let expires = OPERATORS
                .may_load(deps.storage, (&owner, &operator))?
                .filter(|e| include_expired.unwrap_or(false) || !e.is_expired(&env.block))
                .ok_or_else(|| err("operator not found"))?;
            to_json_binary(&OperatorResponse {
                approval: Approval {
                    spender: operator,
                    expires,
                },
            })
        }
        QueryMsg::AllOperators {
            owner,
            include_expired,
            start_after,
            limit,
        } => {
            let owner = deps.api.addr_validate(&owner)?;
            let start = start_after.map(Addr::unchecked);
            let operators = OPERATORS
                .prefix(&owner)
                .range(deps.storage, start.as_ref().map(Bound::exclusive), None, Order::Ascending)
                .filter(|item| {
                    item.as_ref().map_or(true, |(_, e)| {
                        include_expired.unwrap_or(false) || !e.is_expired(&env.block)
                    })
                })
                .take(page_limit(limit))
                .map(|item| item.map(|(spender, expires)| Approval { spender, expires }))
                .collect::<StdResult<Vec<_>>>()?;
            to_json_binary(&OperatorsResponse { operators })
        }
        QueryMsg::NumTokens {} => {
            let count = DOMAINS
                .range(deps.storage, None, None, Order::Ascending)
                .filter(|item| {
                    item.as_ref().map_or(true, |(_, d)| {
                        state(&config, d, env.block.time) == DomainState::Active
                    })
                })
                .count() as u64;
            to_json_binary(&NumTokensResponse { count })
        }
        QueryMsg::ContractInfo {} => to_json_binary(&ContractInfoResponse {
            name: format!("Доменная зона .{}", config.zone),
            symbol: config.zone.to_uppercase(),
        }),
        QueryMsg::NftInfo { token_id } => {
            check_label(&token_id)?;
            let domain = active_domain(deps, &env, &config, &token_id)?;
            to_json_binary(&nft_info(&config, &token_id, &domain))
        }
        QueryMsg::AllNftInfo {
            token_id,
            include_expired,
        } => {
            let (domain, access) =
                owner_of(deps, &env, &config, &token_id, include_expired.unwrap_or(false))?;
            to_json_binary(&AllNftInfoResponse {
                access,
                info: nft_info(&config, &token_id, &domain),
            })
        }
        QueryMsg::Tokens {
            owner,
            start_after,
            limit,
        } => {
            let owner = deps.api.addr_validate(&owner)?;
            let start = start_after.as_deref().map(Bound::exclusive);
            let tokens = OWNED
                .prefix(&owner)
                .keys(deps.storage, start, None, Order::Ascending)
                .filter(|item| {
                    item.as_ref().map_or(true, |label| {
                        DOMAINS
                            .may_load(deps.storage, label)
                            .ok()
                            .flatten()
                            .is_some_and(|d| state(&config, &d, env.block.time) == DomainState::Active)
                    })
                })
                .take(page_limit(limit))
                .collect::<StdResult<Vec<_>>>()?;
            to_json_binary(&TokensResponse { tokens })
        }
        QueryMsg::AllTokens { start_after, limit } => {
            let start = start_after.as_deref().map(Bound::exclusive);
            let tokens = DOMAINS
                .range(deps.storage, start, None, Order::Ascending)
                .filter(|item| {
                    item.as_ref().map_or(true, |(_, d)| {
                        state(&config, d, env.block.time) == DomainState::Active
                    })
                })
                .take(page_limit(limit))
                .map(|item| item.map(|(label, _)| label))
                .collect::<StdResult<Vec<_>>>()?;
            to_json_binary(&TokensResponse { tokens })
        }
        QueryMsg::Minter {} => to_json_binary(&MinterResponse { minter: None }),
    }
}

#[cfg(test)]
mod tests;
