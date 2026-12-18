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

const CONFIG: Item<Config> = Item::new("config");
const LISTINGS: Map<&str, Listing> = Map::new("listings");
/// Индекс по продавцу: (продавец, token_id).
const BY_SELLER: Map<(&Addr, &str), Empty> = Map::new("by_seller");

#[cw_serde]
pub struct Config {
    pub admin: Addr,
    /// Коллекция NFT агентов: чужие токены рынок не принимает.
    pub collection: Addr,
    pub fee_bps: u16,
    pub fee_collector: Addr,
    /// CW20, в которых можно выставлять агентов (BARTR).
    pub cw20_tokens: Vec<Addr>,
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
}

#[cw_serde]
pub struct InstantiateMsg {
    pub collection: String,
    pub fee_bps: u16,
    pub fee_collector: String,
    pub cw20_tokens: Vec<String>,
    /// Без поля — тот, кто создаёт рынок.
    pub admin: Option<String>,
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
    UpdateConfig {
        admin: Option<String>,
        fee_bps: Option<u16>,
        fee_collector: Option<String>,
        cw20_tokens: Option<Vec<String>>,
    },
}

/// Вложенное сообщение `send_nft`.
#[cw_serde]
pub enum NftHook {
    /// Ровно одно из `denom` (только `uaxm`) и `cw20`.
    List {
        price: Uint128,
        denom: Option<String>,
        cw20: Option<String>,
    },
}

/// Вложенное сообщение CW20 `send`.
#[cw_serde]
pub enum TokenHook {
    Buy { token_id: String },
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
}

#[cw_serde]
pub struct ListingsResponse {
    pub listings: Vec<Listing>,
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
    };
    CONFIG.save(deps.storage, &config)?;
    Ok(Response::new().add_attribute("action", "instantiate"))
}

#[cfg_attr(not(feature = "library"), entry_point)]
pub fn execute(deps: DepsMut, env: Env, info: MessageInfo, msg: ExecuteMsg) -> StdResult<Response> {
    let config = CONFIG.load(deps.storage)?;
    if !matches!(msg, ExecuteMsg::Buy { .. }) && !info.funds.is_empty() {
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
            let TokenHook::Buy { token_id } = from_json(&received.msg)?;
            buy(deps, config, buyer, token_id, Currency::Cw20(token), received.amount)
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
    let NftHook::List { price, denom, cw20 } = from_json(&received.msg)?;
    if price.is_zero() {
        return Err(bad("price must be positive"));
    }
    let currency = match (denom, cw20) {
        (Some(denom), None) if denom == NATIVE_DENOM => Currency::Native(denom),
        (None, Some(token)) => {
            let token = deps.api.addr_validate(&token)?;
            if !config.cw20_tokens.contains(&token) {
                return Err(bad("token not accepted"));
            }
            Currency::Cw20(token)
        }
        _ => return Err(bad("set exactly one of denom (uaxm) and cw20")),
    };
    // Коллекция не отдаст один токен дважды, но проверка дешёвая.
    if LISTINGS.has(deps.storage, &received.token_id) {
        return Err(bad("already listed"));
    }
    let listing = Listing {
        token_id: received.token_id.clone(),
        seller: seller.clone(),
        price,
        currency,
        listed_at: env.block.time.seconds(),
    };
    LISTINGS.save(deps.storage, &received.token_id, &listing)?;
    BY_SELLER.save(deps.storage, (&seller, &received.token_id), &Empty {})?;
    Ok(Response::new()
        .add_attribute("action", "list")
        .add_attribute("token_id", received.token_id)
        .add_attribute("seller", seller)
        .add_attribute("price", price))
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
    }
}

#[cfg(test)]
mod tests;
