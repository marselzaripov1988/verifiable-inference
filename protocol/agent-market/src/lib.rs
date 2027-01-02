//! Эскроу-рынок агентов.
//!
//! Продавец выставляет агента, отправляя его NFT сюда (`send_nft` с
//! `{"list":{…}}`). Пока NFT лежит в рынке, держатель NFT — рынок, а сейф
//! агента считает владельцем держателя. Поэтому продавец не может ни
//! вывести монеты из сейфа, ни сменить пары и пределы, ни торговать
//! своим рабочим ключом: покупатель получает сейф таким, каким его видел.
//!
//! Покупка — одна сделка: оплата продавцу (за вычетом комиссии площадки)
//! и передача NFT покупателю. Платить можно в той валюте, в которой
//! выставлен лот: `uaxm` приложенными монетами или CW20 из списка
//! разрешённых (BARTR) через `send` токена с `{"buy":{…}}`. Сумма должна
//! совпасть с ценой лота точно: изменение цены, пока сделка покупателя в
//! пути, делает её недействительной, а не дороже.
//!
//! Аукцион (английский): продавец отправляет NFT с `{"auction":{…}}`,
//! указав стартовую цену и длительность. Ставка — `bid` с монетами или
//! CW20 `send` с `{"bid":{…}}`; она держится в рынке, перебитая ставка сразу
//! возвращается. Следующая ставка выше текущей минимум на шаг (по умолчанию
//! 5%). Ставка в последние минуты (по умолчанию 10) продлевает торги. Шаг,
//! продление и пределы срока — в настройках рынка (`auction`); лот живёт по
//! условиям, с которыми его выставили. После срока
//! любой вызывает `settle`: NFT уходит победителю, деньги — продавцу за
//! вычетом комиссии, а без ставок NFT возвращается продавцу. Снять аукцион
//! продавец может, только пока ставок нет.
//!
//! Имя агента. Продавец может указать имя (`arb-2.agents.axm`); рынок
//! проверяет по доменной зоне, что имя прямо сейчас принадлежит сейфу
//! агента (token_id). Имя-поддомен принадлежит сейфу, а сейф уходит
//! вместе с NFT, поэтому покупатель получает и имя.

use cosmwasm_schema::{cw_serde, QueryResponses};
#[cfg(not(feature = "library"))]
use cosmwasm_std::entry_point;
use cosmwasm_std::{
    coin, from_json, to_json_binary, Addr, BankMsg, Binary, CosmosMsg, Deps, DepsMut, Empty, Env,
    MessageInfo, Order, Response, StdError, StdResult, Uint128, WasmMsg,
};
use cw_storage_plus::{Bound, Item, Map};

pub const NATIVE_DENOM: &str = "uaxm";
/// Комиссия площадки не больше 10%.
pub const FEE_BPS_MAX: u16 = 1_000;
const PAGE_MAX: u32 = 30;
/// Условия аукциона по умолчанию: от часа до 30 дней, шаг 5%, ставка в
/// последние 10 минут продлевает торги на 10 минут от ставки.
pub const AUCTION_MIN_SECONDS: u64 = 3_600;
pub const AUCTION_MAX_SECONDS: u64 = 30 * 86_400;
pub const AUCTION_EXTEND_SECONDS: u64 = 600;
pub const BID_STEP_BPS: u16 = 500;
/// Пределы для администратора: шаг 0,01–50%, продление до суток, срок до
/// года.
const STEP_BPS_MAX: u16 = 5_000;
const EXTEND_SECONDS_MAX: u64 = 86_400;
const DURATION_MAX: u64 = 365 * 86_400;

const CONFIG: Item<Config> = Item::new("config");
const LISTINGS: Map<&str, Listing> = Map::new("listings");
/// Индекс по продавцу: (продавец, token_id).
const BY_SELLER: Map<(&Addr, &str), Empty> = Map::new("by_seller");
const AUCTIONS: Map<&str, Auction> = Map::new("auctions");
/// Индекс аукционов по продавцу: (продавец, token_id).
const AUCTIONS_BY_SELLER: Map<(&Addr, &str), Empty> = Map::new("auctions_by_seller");

#[cw_serde]
pub struct Config {
    pub admin: Addr,
    /// Коллекция NFT агентов: чужие токены рынок не принимает.
    pub collection: Addr,
    pub fee_bps: u16,
    pub fee_collector: Addr,
    /// CW20, в которых можно выставлять агентов (BARTR).
    pub cw20_tokens: Vec<Addr>,
    /// Доменная зона `.axm`: по ней проверяются имена агентов в лотах.
    /// Без зоны имя в лоте указать нельзя.
    #[serde(default)]
    pub zone: Option<Addr>,
    /// Условия новых аукционов. Идущие торги живут по условиям, с
    /// которыми их выставили.
    #[serde(default)]
    pub auction: AuctionRules,
}

#[cw_serde]
pub struct AuctionRules {
    pub min_duration: u64,
    pub max_duration: u64,
    /// Шаг ставки от текущей, в сотых долях процента (500 = 5%).
    pub step_bps: u16,
    /// Ставка ближе этого к концу продлевает торги до «ставка + столько».
    pub extend_seconds: u64,
}

impl Default for AuctionRules {
    fn default() -> Self {
        AuctionRules {
            min_duration: AUCTION_MIN_SECONDS,
            max_duration: AUCTION_MAX_SECONDS,
            step_bps: BID_STEP_BPS,
            extend_seconds: AUCTION_EXTEND_SECONDS,
        }
    }
}

fn check_rules(r: &AuctionRules) -> StdResult<()> {
    if r.min_duration == 0 || r.min_duration > r.max_duration || r.max_duration > DURATION_MAX {
        return Err(bad("durations must satisfy 0 < min <= max <= 365 days"));
    }
    if r.step_bps == 0 || r.step_bps > STEP_BPS_MAX {
        return Err(bad("step_bps must be from 1 to 5000"));
    }
    if r.extend_seconds > EXTEND_SECONDS_MAX {
        return Err(bad("extend_seconds must be at most 86400"));
    }
    Ok(())
}

fn default_step() -> u16 {
    BID_STEP_BPS
}

fn default_extend() -> u64 {
    AUCTION_EXTEND_SECONDS
}

#[cw_serde]
pub enum Currency {
    Native(String),
    Cw20(Addr),
}

#[cw_serde]
pub struct Listing {
    pub token_id: String,
    pub seller: Addr,
    pub price: Uint128,
    pub currency: Currency,
    /// Время выставления, секунды UNIX.
    pub listed_at: u64,
    /// Имя агента в зоне (`arb-2.agents.axm`), проверенное при выставлении.
    #[serde(default)]
    pub name: Option<String>,
}

#[cw_serde]
pub struct Bid {
    pub bidder: Addr,
    pub amount: Uint128,
    /// Время ставки, секунды UNIX.
    pub at: u64,
}

#[cw_serde]
pub struct Auction {
    pub token_id: String,
    pub seller: Addr,
    pub currency: Currency,
    /// Первая ставка не ниже этой суммы.
    pub start_price: Uint128,
    pub started_at: u64,
    /// Окончание торгов; ставка в последние 10 минут его сдвигает.
    pub ends_at: u64,
    pub highest: Option<Bid>,
    pub bids: u32,
    #[serde(default)]
    pub name: Option<String>,
    /// Шаг и продление этого лота — из настроек на момент выставления.
    #[serde(default = "default_step")]
    pub step_bps: u16,
    #[serde(default = "default_extend")]
    pub extend_seconds: u64,
}

#[cw_serde]
pub struct InstantiateMsg {
    pub collection: String,
    pub fee_bps: u16,
    pub fee_collector: String,
    pub cw20_tokens: Vec<String>,
    /// Без поля — тот, кто создаёт рынок.
    pub admin: Option<String>,
    /// Без поля — условия по умолчанию.
    #[serde(default)]
    pub auction: Option<AuctionRules>,
}

#[cw_serde]
pub enum ExecuteMsg {
    /// Коллекция: NFT отправлен сюда через `send_nft`.
    ReceiveNft(Cw721ReceiveMsg),
    /// CW20: токен отправлен сюда через `send`.
    Receive(Cw20ReceiveMsg),
    /// Купить за `uaxm`: приложить ровно цену лота.
    Buy { token_id: String },
    /// Продавец: снять с продажи, NFT вернётся ему.
    CancelListing { token_id: String },
    /// Продавец: новая цена в той же валюте.
    UpdatePrice { token_id: String, price: Uint128 },
    /// Ставка в `uaxm`: приложить сумму ставки одной монетой.
    Bid { token_id: String },
    /// Кто угодно после окончания торгов: NFT победителю, деньги продавцу.
    Settle { token_id: String },
    /// Продавец: снять аукцион без ставок, NFT вернётся ему.
    CancelAuction { token_id: String },
    UpdateConfig {
        admin: Option<String>,
        fee_bps: Option<u16>,
        fee_collector: Option<String>,
        cw20_tokens: Option<Vec<String>>,
        /// Адрес доменной зоны; пустая строка убирает её.
        zone: Option<String>,
        /// Условия новых аукционов; на идущие торги не влияют.
        auction: Option<AuctionRules>,
    },
}

#[cw_serde]
pub struct MigrateMsg {}

/// Вложенное сообщение `send_nft`.
#[cw_serde]
pub enum NftHook {
    /// Ровно одно из `denom` (только `uaxm`) и `cw20`.
    List {
        price: Uint128,
        denom: Option<String>,
        cw20: Option<String>,
        /// Имя агента в зоне; рынок проверит, что им владеет сейф.
        name: Option<String>,
    },
    /// Английский аукцион. Валюта — как у `list`.
    Auction {
        start_price: Uint128,
        /// Длительность в секундах, от 3600 до 30 дней.
        duration: u64,
        denom: Option<String>,
        cw20: Option<String>,
        name: Option<String>,
    },
}

/// Вложенное сообщение CW20 `send`.
#[cw_serde]
pub enum TokenHook {
    Buy { token_id: String },
    Bid { token_id: String },
}

#[cw_serde]
pub struct Cw721ReceiveMsg {
    pub sender: String,
    pub token_id: String,
    pub msg: Binary,
}

#[cw_serde]
pub struct Cw20ReceiveMsg {
    pub sender: String,
    pub amount: Uint128,
    pub msg: Binary,
}

#[cw_serde]
#[derive(QueryResponses)]
pub enum QueryMsg {
    #[returns(Config)]
    Config {},
    #[returns(Option<Listing>)]
    Listing { token_id: String },
    /// Все лоты по token_id, страницами по 30.
    #[returns(ListingsResponse)]
    Listings {
        start_after: Option<String>,
        limit: Option<u32>,
    },
    #[returns(ListingsResponse)]
    ListingsBySeller {
        seller: String,
        start_after: Option<String>,
        limit: Option<u32>,
    },
    #[returns(Option<Auction>)]
    Auction { token_id: String },
    /// Все аукционы (идущие и ждущие `settle`), страницами по 30.
    #[returns(AuctionsResponse)]
    Auctions {
        start_after: Option<String>,
        limit: Option<u32>,
    },
    #[returns(AuctionsResponse)]
    AuctionsBySeller {
        seller: String,
        start_after: Option<String>,
        limit: Option<u32>,
    },
}

#[cw_serde]
pub struct ListingsResponse {
    pub listings: Vec<Listing>,
}

#[cw_serde]
pub struct AuctionsResponse {
    pub auctions: Vec<Auction>,
}

#[cw_serde]
enum ZoneQuery {
    Resolve { name: String },
}

/// Ответ зоны на `resolve`; остальные поля не нужны.
#[derive(serde::Deserialize)]
struct Resolved {
    name: String,
    owner: String,
}

#[cw_serde]
enum CollectionExecute {
    TransferNft { recipient: String, token_id: String },
}

#[cw_serde]
enum Cw20Execute {
    Transfer { recipient: String, amount: Uint128 },
}

fn bad(message: &str) -> StdError {
    StdError::generic_err(message)
}

fn check_fee(fee_bps: u16) -> StdResult<()> {
    if fee_bps > FEE_BPS_MAX {
        return Err(bad("fee_bps must be at most 1000"));
    }
    Ok(())
}

fn validate_all(deps: Deps, addrs: Vec<String>) -> StdResult<Vec<Addr>> {
    addrs.iter().map(|a| deps.api.addr_validate(a)).collect()
}

#[cfg_attr(not(feature = "library"), entry_point)]
pub fn instantiate(
    deps: DepsMut,
    _env: Env,
    info: MessageInfo,
    msg: InstantiateMsg,
) -> StdResult<Response> {
    check_fee(msg.fee_bps)?;
    let admin = match msg.admin {
        Some(admin) => deps.api.addr_validate(&admin)?,
        None => info.sender,
    };
    let config = Config {
        admin,
        collection: deps.api.addr_validate(&msg.collection)?,
        fee_bps: msg.fee_bps,
        fee_collector: deps.api.addr_validate(&msg.fee_collector)?,
        cw20_tokens: validate_all(deps.as_ref(), msg.cw20_tokens)?,
        zone: None,
        auction: msg.auction.unwrap_or_default(),
    };
    check_rules(&config.auction)?;
    CONFIG.save(deps.storage, &config)?;
    Ok(Response::new().add_attribute("action", "instantiate"))
}

#[cfg_attr(not(feature = "library"), entry_point)]
pub fn execute(deps: DepsMut, env: Env, info: MessageInfo, msg: ExecuteMsg) -> StdResult<Response> {
    let config = CONFIG.load(deps.storage)?;
    if !matches!(msg, ExecuteMsg::Buy { .. } | ExecuteMsg::Bid { .. }) && !info.funds.is_empty() {
        return Err(bad("no funds expected"));
    }
    match msg {
        ExecuteMsg::ReceiveNft(received) => list(deps, env, info, config, received),
        ExecuteMsg::Receive(received) => {
            let token = info.sender;
            if !config.cw20_tokens.contains(&token) {
                return Err(bad("token not accepted"));
            }
            let buyer = deps.api.addr_validate(&received.sender)?;
            match from_json(&received.msg)? {
                TokenHook::Buy { token_id } => {
                    buy(deps, config, buyer, token_id, Currency::Cw20(token), received.amount)
                }
                TokenHook::Bid { token_id } => {
                    bid(deps, env, buyer, token_id, Currency::Cw20(token), received.amount)
                }
            }
        }
        ExecuteMsg::Bid { token_id } => {
            let [paid] = info.funds.as_slice() else {
                return Err(bad("attach exactly one coin"));
            };
            bid(
                deps,
                env,
                info.sender.clone(),
                token_id,
                Currency::Native(paid.denom.clone()),
                paid.amount,
            )
        }
        ExecuteMsg::Settle { token_id } => settle(deps, env, config, token_id),
        ExecuteMsg::CancelAuction { token_id } => {
            let auction = AUCTIONS.load(deps.storage, &token_id)?;
            if info.sender != auction.seller {
                return Err(bad("seller required"));
            }
            if auction.highest.is_some() {
                return Err(bad("auction has bids"));
            }
            remove_auction(deps, &auction);
            Ok(Response::new()
                .add_message(transfer_nft(&config, &auction.seller, &token_id)?)
                .add_attribute("action", "cancel_auction")
                .add_attribute("token_id", token_id)
                .add_attribute("seller", auction.seller))
        }
        ExecuteMsg::Buy { token_id } => {
            let [paid] = info.funds.as_slice() else {
                return Err(bad("attach exactly one coin"));
            };
            buy(
                deps,
                config,
                info.sender.clone(),
                token_id,
                Currency::Native(paid.denom.clone()),
                paid.amount,
            )
        }
        ExecuteMsg::CancelListing { token_id } => {
            let listing = LISTINGS.load(deps.storage, &token_id)?;
            if info.sender != listing.seller {
                return Err(bad("seller required"));
            }
            remove(deps, &listing);
            Ok(Response::new()
                .add_message(transfer_nft(&config, &listing.seller, &token_id)?)
                .add_attribute("action", "cancel_listing")
                .add_attribute("token_id", token_id)
                .add_attribute("seller", listing.seller))
        }
        ExecuteMsg::UpdatePrice { token_id, price } => {
            let mut listing = LISTINGS.load(deps.storage, &token_id)?;
            if info.sender != listing.seller {
                return Err(bad("seller required"));
            }
            if price.is_zero() {
                return Err(bad("price must be positive"));
            }
            listing.price = price;
            LISTINGS.save(deps.storage, &token_id, &listing)?;
            Ok(Response::new()
                .add_attribute("action", "update_price")
                .add_attribute("token_id", token_id)
                .add_attribute("price", price))
        }
        ExecuteMsg::UpdateConfig {
            admin,
            fee_bps,
            fee_collector,
            cw20_tokens,
            zone,
            auction,
        } => {
            let mut config = config;
            if info.sender != config.admin {
                return Err(bad("admin required"));
            }
            if let Some(admin) = admin {
                config.admin = deps.api.addr_validate(&admin)?;
            }
            if let Some(fee_bps) = fee_bps {
                check_fee(fee_bps)?;
                config.fee_bps = fee_bps;
            }
            if let Some(collector) = fee_collector {
                config.fee_collector = deps.api.addr_validate(&collector)?;
            }
            if let Some(tokens) = cw20_tokens {
                config.cw20_tokens = validate_all(deps.as_ref(), tokens)?;
            }
            if let Some(rules) = auction {
                check_rules(&rules)?;
                config.auction = rules;
            }
            if let Some(zone) = zone {
                config.zone = if zone.is_empty() {
                    None
                } else {
                    Some(deps.api.addr_validate(&zone)?)
                };
            }
            CONFIG.save(deps.storage, &config)?;
            Ok(Response::new().add_attribute("action", "update_config"))
        }
    }
}

fn list(
    deps: DepsMut,
    env: Env,
    info: MessageInfo,
    config: Config,
    received: Cw721ReceiveMsg,
) -> StdResult<Response> {
    if info.sender != config.collection {
        return Err(bad("only agent NFTs are accepted"));
    }
    let seller = deps.api.addr_validate(&received.sender)?;
    let token_id = received.token_id;
    // Коллекция не отдаст один токен дважды, но проверка дешёвая.
    if LISTINGS.has(deps.storage, &token_id) || AUCTIONS.has(deps.storage, &token_id) {
        return Err(bad("already listed"));
    }
    let now = env.block.time.seconds();
    match from_json(&received.msg)? {
        NftHook::List {
            price,
            denom,
            cw20,
            name,
        } => {
            if price.is_zero() {
                return Err(bad("price must be positive"));
            }
            let currency = currency_of(deps.as_ref(), &config, denom, cw20)?;
            let name = check_name(deps.as_ref(), &config, &token_id, name)?;
            let listing = Listing {
                token_id: token_id.clone(),
                seller: seller.clone(),
                price,
                currency,
                listed_at: now,
                name: name.clone(),
            };
            LISTINGS.save(deps.storage, &token_id, &listing)?;
            BY_SELLER.save(deps.storage, (&seller, &token_id), &Empty {})?;
            Ok(Response::new()
                .add_attribute("action", "list")
                .add_attribute("token_id", token_id)
                .add_attribute("seller", seller)
                .add_attribute("price", price)
                .add_attributes(name.map(|n| ("name", n))))
        }
        NftHook::Auction {
            start_price,
            duration,
            denom,
            cw20,
            name,
        } => {
            if start_price.is_zero() {
                return Err(bad("start_price must be positive"));
            }
            let rules = &config.auction;
            if !(rules.min_duration..=rules.max_duration).contains(&duration) {
                return Err(StdError::generic_err(format!(
                    "duration must be from {} to {} seconds",
                    rules.min_duration, rules.max_duration
                )));
            }
            let currency = currency_of(deps.as_ref(), &config, denom, cw20)?;
            let name = check_name(deps.as_ref(), &config, &token_id, name)?;
            let auction = Auction {
                token_id: token_id.clone(),
                seller: seller.clone(),
                currency,
                start_price,
                started_at: now,
                ends_at: now + duration,
                highest: None,
                bids: 0,
                name: name.clone(),
                step_bps: config.auction.step_bps,
                extend_seconds: config.auction.extend_seconds,
            };
            AUCTIONS.save(deps.storage, &token_id, &auction)?;
            AUCTIONS_BY_SELLER.save(deps.storage, (&seller, &token_id), &Empty {})?;
            Ok(Response::new()
                .add_attribute("action", "auction")
                .add_attribute("token_id", token_id)
                .add_attribute("seller", seller)
                .add_attribute("start_price", start_price)
                .add_attribute("ends_at", auction.ends_at.to_string())
                .add_attributes(name.map(|n| ("name", n))))
        }
    }
}

fn currency_of(
    deps: Deps,
    config: &Config,
    denom: Option<String>,
    cw20: Option<String>,
) -> StdResult<Currency> {
    match (denom, cw20) {
        (Some(denom), None) if denom == NATIVE_DENOM => Ok(Currency::Native(denom)),
        (None, Some(token)) => {
            let token = deps.api.addr_validate(&token)?;
            if !config.cw20_tokens.contains(&token) {
                return Err(bad("token not accepted"));
            }
            Ok(Currency::Cw20(token))
        }
        _ => Err(bad("set exactly one of denom (uaxm) and cw20")),
    }
}

/// Имя в лоте должно действовать и принадлежать сейфу агента (token_id):
/// тогда оно уходит покупателю вместе с сейфом. Возвращает полное имя,
/// как его пишет зона.
fn check_name(
    deps: Deps,
    config: &Config,
    token_id: &str,
    name: Option<String>,
) -> StdResult<Option<String>> {
    let Some(name) = name else {
        return Ok(None);
    };
    let Some(zone) = &config.zone else {
        return Err(bad("names are not enabled: zone is not set"));
    };
    let resolved: Option<Resolved> = deps
        .querier
        .query_wasm_smart(zone, &ZoneQuery::Resolve { name })?;
    match resolved {
        Some(r) if r.owner == token_id => Ok(Some(r.name)),
        Some(_) => Err(bad("name must be owned by the agent account")),
        None => Err(bad("name is not active")),
    }
}

/// Имя из лота всё ещё действует и принадлежит сейфу. Лот без имени — да.
fn name_still_held(
    deps: Deps,
    config: &Config,
    token_id: &str,
    name: &Option<String>,
) -> StdResult<bool> {
    let (Some(name), Some(zone)) = (name, &config.zone) else {
        return Ok(name.is_none());
    };
    let resolved: Option<Resolved> = deps.querier.query_wasm_smart(
        zone,
        &ZoneQuery::Resolve {
            name: name.clone(),
        },
    )?;
    Ok(matches!(resolved, Some(r) if r.owner == token_id))
}

fn bid(
    deps: DepsMut,
    env: Env,
    bidder: Addr,
    token_id: String,
    paid_in: Currency,
    amount: Uint128,
) -> StdResult<Response> {
    let mut auction = AUCTIONS.load(deps.storage, &token_id)?;
    let now = env.block.time.seconds();
    if now >= auction.ends_at {
        return Err(bad("auction ended"));
    }
    if paid_in != auction.currency {
        return Err(bad("bid must be in the auction currency"));
    }
    if bidder == auction.seller {
        return Err(bad("seller cannot bid"));
    }
    let min = match &auction.highest {
        None => auction.start_price,
        Some(top) => {
            let step = top
                .amount
                .multiply_ratio(auction.step_bps as u128, 10_000u128)
                .max(Uint128::one());
            top.amount.checked_add(step)?
        }
    };
    if amount < min {
        return Err(StdError::generic_err(format!("bid must be at least {min}")));
    }
    let mut response = Response::new();
    if let Some(prev) = auction.highest.take() {
        response = response
            .add_message(pay(&auction.currency, &prev.bidder, prev.amount)?)
            .add_attribute("refunded", prev.bidder);
    }
    auction.highest = Some(Bid {
        bidder: bidder.clone(),
        amount,
        at: now,
    });
    auction.bids += 1;
    if auction.ends_at - now < auction.extend_seconds {
        auction.ends_at = now + auction.extend_seconds;
    }
    AUCTIONS.save(deps.storage, &token_id, &auction)?;
    Ok(response
        .add_attribute("action", "bid")
        .add_attribute("token_id", token_id)
        .add_attribute("bidder", bidder)
        .add_attribute("amount", amount)
        .add_attribute("ends_at", auction.ends_at.to_string()))
}

fn settle(deps: DepsMut, env: Env, config: Config, token_id: String) -> StdResult<Response> {
    let auction = AUCTIONS.load(deps.storage, &token_id)?;
    if env.block.time.seconds() < auction.ends_at {
        return Err(bad("auction is still running"));
    }
    let name_held = name_still_held(deps.as_ref(), &config, &token_id, &auction.name)?;
    remove_auction(deps, &auction);
    let response = Response::new()
        .add_attribute("action", "settle")
        .add_attribute("token_id", &token_id)
        .add_attribute("seller", &auction.seller);
    let Some(win) = auction.highest else {
        return Ok(response
            .add_message(transfer_nft(&config, &auction.seller, &token_id)?)
            .add_attribute("result", "no_bids"));
    };
    // Имя, под которым шли торги, пропало (истекло, поддомен снят
    // владельцем родителя): сделка не состоялась, ставка — назад победителю.
    if !name_held {
        return Ok(response
            .add_message(pay(&auction.currency, &win.bidder, win.amount)?)
            .add_message(transfer_nft(&config, &auction.seller, &token_id)?)
            .add_attribute("result", "name_lost")
            .add_attribute("refunded", win.bidder));
    }
    let fee = win.amount.multiply_ratio(config.fee_bps, 10_000u128);
    let proceeds = win.amount.checked_sub(fee)?;
    let mut response = response;
    for (to, amount) in [(&auction.seller, proceeds), (&config.fee_collector, fee)] {
        if !amount.is_zero() {
            response = response.add_message(pay(&auction.currency, to, amount)?);
        }
    }
    Ok(response
        .add_message(transfer_nft(&config, &win.bidder, &token_id)?)
        .add_attribute("result", "sold")
        .add_attribute("buyer", win.bidder)
        .add_attribute("price", win.amount)
        .add_attribute("fee", fee))
}

fn remove_auction(deps: DepsMut, auction: &Auction) {
    AUCTIONS.remove(deps.storage, &auction.token_id);
    AUCTIONS_BY_SELLER.remove(deps.storage, (&auction.seller, &auction.token_id));
}

fn buy(
    deps: DepsMut,
    config: Config,
    buyer: Addr,
    token_id: String,
    paid_in: Currency,
    paid: Uint128,
) -> StdResult<Response> {
    let listing = LISTINGS.load(deps.storage, &token_id)?;
    if paid_in != listing.currency || paid != listing.price {
        return Err(bad("payment must match the listing price and currency"));
    }
    if buyer == listing.seller {
        return Err(bad("seller cannot buy own listing"));
    }
    if !name_still_held(deps.as_ref(), &config, &token_id, &listing.name)? {
        return Err(bad("name is no longer owned by the agent account"));
    }
    let fee = listing.price.multiply_ratio(config.fee_bps, 10_000u128);
    let proceeds = listing.price.checked_sub(fee)?;
    remove(deps, &listing);
    let mut response = Response::new();
    for (to, amount) in [(&listing.seller, proceeds), (&config.fee_collector, fee)] {
        if !amount.is_zero() {
            response = response.add_message(pay(&listing.currency, to, amount)?);
        }
    }
    Ok(response
        .add_message(transfer_nft(&config, &buyer, &token_id)?)
        .add_attribute("action", "buy")
        .add_attribute("token_id", token_id)
        .add_attribute("seller", listing.seller)
        .add_attribute("buyer", buyer)
        .add_attribute("price", listing.price)
        .add_attribute("fee", fee))
}

fn pay(currency: &Currency, to: &Addr, amount: Uint128) -> StdResult<CosmosMsg> {
    Ok(match currency {
        Currency::Native(denom) => BankMsg::Send {
            to_address: to.to_string(),
            amount: vec![coin(amount.u128(), denom)],
        }
        .into(),
        Currency::Cw20(token) => WasmMsg::Execute {
            contract_addr: token.to_string(),
            msg: to_json_binary(&Cw20Execute::Transfer {
                recipient: to.to_string(),
                amount,
            })?,
            funds: vec![],
        }
        .into(),
    })
}

fn transfer_nft(config: &Config, to: &Addr, token_id: &str) -> StdResult<CosmosMsg> {
    Ok(WasmMsg::Execute {
        contract_addr: config.collection.to_string(),
        msg: to_json_binary(&CollectionExecute::TransferNft {
            recipient: to.to_string(),
            token_id: token_id.to_string(),
        })?,
        funds: vec![],
    }
    .into())
}

fn remove(deps: DepsMut, listing: &Listing) {
    LISTINGS.remove(deps.storage, &listing.token_id);
    BY_SELLER.remove(deps.storage, (&listing.seller, &listing.token_id));
}

#[cfg_attr(not(feature = "library"), entry_point)]
pub fn query(deps: Deps, _env: Env, msg: QueryMsg) -> StdResult<Binary> {
    match msg {
        QueryMsg::Config {} => to_json_binary(&CONFIG.load(deps.storage)?),
        QueryMsg::Listing { token_id } => to_json_binary(&LISTINGS.may_load(deps.storage, &token_id)?),
        QueryMsg::Listings { start_after, limit } => {
            let limit = limit.unwrap_or(PAGE_MAX).min(PAGE_MAX) as usize;
            let listings = LISTINGS
                .range(
                    deps.storage,
                    start_after.as_deref().map(Bound::exclusive),
                    None,
                    Order::Ascending,
                )
                .take(limit)
                .map(|item| item.map(|(_, listing)| listing))
                .collect::<StdResult<Vec<_>>>()?;
            to_json_binary(&ListingsResponse { listings })
        }
        QueryMsg::ListingsBySeller {
            seller,
            start_after,
            limit,
        } => {
            let seller = deps.api.addr_validate(&seller)?;
            let limit = limit.unwrap_or(PAGE_MAX).min(PAGE_MAX) as usize;
            let listings = BY_SELLER
                .prefix(&seller)
                .keys(
                    deps.storage,
                    start_after.as_deref().map(Bound::exclusive),
                    None,
                    Order::Ascending,
                )
                .take(limit)
                .map(|key| LISTINGS.load(deps.storage, &key?))
                .collect::<StdResult<Vec<_>>>()?;
            to_json_binary(&ListingsResponse { listings })
        }
        QueryMsg::Auction { token_id } => to_json_binary(&AUCTIONS.may_load(deps.storage, &token_id)?),
        QueryMsg::Auctions { start_after, limit } => {
            let limit = limit.unwrap_or(PAGE_MAX).min(PAGE_MAX) as usize;
            let auctions = AUCTIONS
                .range(
                    deps.storage,
                    start_after.as_deref().map(Bound::exclusive),
                    None,
                    Order::Ascending,
                )
                .take(limit)
                .map(|item| item.map(|(_, auction)| auction))
                .collect::<StdResult<Vec<_>>>()?;
            to_json_binary(&AuctionsResponse { auctions })
        }
        QueryMsg::AuctionsBySeller {
            seller,
            start_after,
            limit,
        } => {
            let seller = deps.api.addr_validate(&seller)?;
            let limit = limit.unwrap_or(PAGE_MAX).min(PAGE_MAX) as usize;
            let auctions = AUCTIONS_BY_SELLER
                .prefix(&seller)
                .keys(
                    deps.storage,
                    start_after.as_deref().map(Bound::exclusive),
                    None,
                    Order::Ascending,
                )
                .take(limit)
                .map(|key| AUCTIONS.load(deps.storage, &key?))
                .collect::<StdResult<Vec<_>>>()?;
            to_json_binary(&AuctionsResponse { auctions })
        }
    }
}

/// Обновление кода рынка (админ контракта — ключ администратора). Лоты и
/// настройки сохраняются; новые поля старых записей читаются как пустые.
#[cfg_attr(not(feature = "library"), entry_point)]
pub fn migrate(_deps: DepsMut, _env: Env, _msg: MigrateMsg) -> StdResult<Response> {
    Ok(Response::new().add_attribute("action", "migrate"))
}

#[cfg(test)]
mod tests;

#[cfg(test)]
mod auction_tests;
