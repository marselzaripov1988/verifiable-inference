//! Продажа агента целиком: фабрика → коллекция → сейф → рынок, и попытки
//! продавца забрать что-то из сейфа, пока агент на продаже.

use super::*;
use agent_account::trade::Execute as Trade;
use cosmwasm_std::{coins, Addr, Empty};
use cw_multi_test::{App, AppBuilder, AppResponse, Contract, ContractWrapper, Executor};

pub(crate) const ALICE: &str = "alice";
pub(crate) const BOB: &str = "bob";
pub(crate) const CAROL: &str = "carol";
pub(crate) const RUNTIME: &str = "runtime";
pub(crate) const TREASURY: &str = "treasury";

fn market_code() -> Box<dyn Contract<Empty>> {
    Box::new(ContractWrapper::new(execute, instantiate, query))
}

fn collection_code() -> Box<dyn Contract<Empty>> {
    Box::new(ContractWrapper::new(
        agent_collection::execute,
        agent_collection::instantiate,
        agent_collection::query,
    ))
}

fn account_code() -> Box<dyn Contract<Empty>> {
    Box::new(
        ContractWrapper::new(
            agent_account::execute,
            agent_account::instantiate,
            agent_account::query,
        )
        .with_reply(agent_account::reply),
    )
}

fn factory_code() -> Box<dyn Contract<Empty>> {
    Box::new(
        ContractWrapper::new(
            agent_factory::execute,
            agent_factory::instantiate,
            agent_factory::query,
        )
        .with_reply(agent_factory::reply),
    )
}

fn cw20_code() -> Box<dyn Contract<Empty>> {
    Box::new(ContractWrapper::new(
        cw20_base::contract::execute,
        cw20_base::contract::instantiate,
        cw20_base::contract::query,
    ))
}

pub(crate) struct Env_ {
    pub(crate) app: App,
    pub(crate) factory: Addr,
    pub(crate) collection: Addr,
    pub(crate) market: Addr,
    pub(crate) bartr: Addr,
}

pub(crate) fn setup() -> Env_ {
    let mut app = AppBuilder::new().build(|router, _, storage| {
        for who in [ALICE, BOB, CAROL, "whale"] {
            router
                .bank
                .init_balance(storage, &Addr::unchecked(who), coins(10_000, NATIVE_DENOM))
                .unwrap();
        }
    });
    let admin = Addr::unchecked("admin");
    let account_id = app.store_code(account_code());
    let factory_id = app.store_code(factory_code());
    let collection_id = app.store_code(collection_code());
    let market_id = app.store_code(market_code());
    let cw20_id = app.store_code(cw20_code());

    let factory = app
        .instantiate_contract(
            factory_id,
            admin.clone(),
            &agent_factory::InstantiateMsg {
                account_code_id: account_id,
                registry: "registry".into(),
                admin: None,
            },
            &[],
            "factory",
            None,
        )
        .unwrap();
    let collection = app
        .instantiate_contract(
            collection_id,
            admin.clone(),
            &agent_collection::InstantiateMsg {
                name: "Axiome SPOT agents".into(),
                symbol: "AGENT".into(),
                minter: factory.to_string(),
            },
            &[],
            "collection",
            None,
        )
        .unwrap();
    app.execute_contract(
        admin.clone(),
        factory.clone(),
        &agent_factory::ExecuteMsg::UpdateConfig {
            account_code_id: None,
            registry: None,
            admin: None,
            collection: Some(collection.to_string()),
        },
        &[],
    )
    .unwrap();
    let bartr = app
        .instantiate_contract(
            cw20_id,
            admin.clone(),
            &cw20_base::msg::InstantiateMsg {
                name: "BARTR".into(),
                symbol: "BARTR".into(),
                decimals: 6,
                initial_balances: vec![cw20::Cw20Coin {
                    address: BOB.into(),
                    amount: Uint128::new(50_000),
                }],
                mint: None,
                marketing: None,
            },
            &[],
            "bartr",
            None,
        )
        .unwrap();
    let market = app
        .instantiate_contract(
            market_id,
            admin,
            &InstantiateMsg {
                collection: collection.to_string(),
                fee_bps: 200,
                fee_collector: TREASURY.into(),
                cw20_tokens: vec![bartr.to_string()],
                admin: None,
                auction: None,
            },
            &[],
            "market",
            None,
        )
        .unwrap();
    Env_ {
        app,
        factory,
        collection,
        market,
        bartr,
    }
}

impl Env_ {
    pub(crate) fn create_agent(&mut self, owner: &str, deposit: u128) -> Addr {
        let res = self
            .app
            .execute_contract(
                Addr::unchecked(owner),
                self.factory.clone(),
                &agent_factory::ExecuteMsg::CreateAccount {
                    daily_limit: Uint128::new(1_000),
                    registry: None,
                    label: None,
                    token_uri: Some("https://example.org/agent.json".into()),
                },
                &if deposit == 0 { vec![] } else { coins(deposit, NATIVE_DENOM) },
            )
            .unwrap();
        cosmwasm_std::from_json(res.data.unwrap()).unwrap()
    }

    pub(crate) fn nft_owner(&self, agent: &Addr) -> String {
        let res: cw721::OwnerOfResponse = self
            .app
            .wrap()
            .query_wasm_smart(
                &self.collection,
                &agent_collection::QueryMsg::OwnerOf {
                    token_id: agent.to_string(),
                    include_expired: None,
                },
            )
            .unwrap();
        res.owner
    }

    pub(crate) fn account(&self, agent: &Addr) -> agent_account::Account {
        self.app
            .wrap()
            .query_wasm_smart(agent, &agent_account::QueryMsg::Account {})
            .unwrap()
    }

    pub(crate) fn can_read(&self, agent: &Addr, who: &str) -> bool {
        self.app
            .wrap()
            .query_wasm_smart(
                agent,
                &agent_account::QueryMsg::CanReadResult {
                    address: who.into(),
                },
            )
            .unwrap()
    }

    pub(crate) fn balance(&self, who: &str) -> u128 {
        self.app
            .wrap()
            .query_balance(who, NATIVE_DENOM)
            .unwrap()
            .amount
            .u128()
    }

    pub(crate) fn bartr_balance(&self, who: &str) -> u128 {
        let res: cw20::BalanceResponse = self
            .app
            .wrap()
            .query_wasm_smart(
                &self.bartr,
                &cw20::Cw20QueryMsg::Balance {
                    address: who.into(),
                },
            )
            .unwrap();
        res.balance.u128()
    }

    pub(crate) fn agent_exec(
        &mut self,
        sender: &str,
        agent: &Addr,
        msg: &agent_account::ExecuteMsg,
    ) -> anyhow::Result<AppResponse> {
        self.app
            .execute_contract(Addr::unchecked(sender), agent.clone(), msg, &[])
    }

    pub(crate) fn list(&mut self, seller: &str, agent: &Addr, hook: &NftHook) -> anyhow::Result<AppResponse> {
        self.app.execute_contract(
            Addr::unchecked(seller),
            self.collection.clone(),
            &agent_collection::ExecuteMsg::SendNft {
                contract: self.market.to_string(),
                token_id: agent.to_string(),
                msg: to_json_binary(hook).unwrap(),
            },
            &[],
        )
    }

    pub(crate) fn list_axm(&mut self, seller: &str, agent: &Addr, price: u128) {
        self.list(
            seller,
            agent,
            &NftHook::List {
                price: Uint128::new(price),
                denom: Some(NATIVE_DENOM.into()),
                cw20: None,
                name: None,
            },
        )
        .unwrap();
    }

    pub(crate) fn listing(&self, agent: &Addr) -> Option<Listing> {
        self.app
            .wrap()
            .query_wasm_smart(
                &self.market,
                &QueryMsg::Listing {
                    token_id: agent.to_string(),
                },
            )
            .unwrap()
    }
}

pub(crate) fn set_runtime(env: &mut Env_, owner: &str, agent: &Addr) {
    let expires_at = env.app.block_info().time.seconds() + 86_400;
    env.agent_exec(
        owner,
        agent,
        &agent_account::ExecuteMsg::SetRuntime {
            address: RUNTIME.into(),
            expires_at,
        },
    )
    .unwrap();
}

fn withdraw(amount: u128) -> agent_account::ExecuteMsg {
    agent_account::ExecuteMsg::Withdraw {
        amount: Uint128::new(amount),
    }
}

fn runtime_trade() -> agent_account::ExecuteMsg {
    agent_account::ExecuteMsg::Trade(Trade::CancelOrder {
        pool: "pool".into(),
        id: 1,
    })
}

pub(crate) fn err_text(res: anyhow::Result<AppResponse>) -> String {
    format!("{:?}", res.unwrap_err())
}

#[test]
fn factory_mints_the_agent_nft_to_its_creator() {
    let mut env = setup();
    let agent = env.create_agent(ALICE, 1_000);

    assert_eq!(env.nft_owner(&agent), ALICE);
    assert_eq!(env.account(&agent).owner, ALICE);
    assert_eq!(env.account(&agent).collection, Some(env.collection.clone()));
    assert_eq!(env.balance(agent.as_str()), 1_000);
    let info: cw721::NftInfoResponse<Option<Empty>> = env
        .app
        .wrap()
        .query_wasm_smart(
            &env.collection,
            &agent_collection::QueryMsg::NftInfo {
                token_id: agent.to_string(),
            },
        )
        .unwrap();
    assert_eq!(info.token_uri.as_deref(), Some("https://example.org/agent.json"));

    // Передача — только через коллекцию, сжигать нельзя.
    let direct = env.agent_exec(
        ALICE,
        &agent,
        &agent_account::ExecuteMsg::TransferNft {
            recipient: BOB.into(),
            token_id: "1".into(),
        },
    );
    assert!(err_text(direct).contains("collection"));
    let burn = env.app.execute_contract(
        Addr::unchecked(ALICE),
        env.collection.clone(),
        &agent_collection::ExecuteMsg::Burn {
            token_id: agent.to_string(),
        },
        &[],
    );
    assert!(err_text(burn).contains("cannot be burned"));
}

#[test]
fn listed_agent_is_frozen_for_the_seller_and_their_runtime() {
    let mut env = setup();
    let agent = env.create_agent(ALICE, 1_000);
    set_runtime(&mut env, ALICE, &agent);
    assert!(env.can_read(&agent, RUNTIME));
    // До продажи рабочий ключ проходит проверку прав (дальше падает на
    // отсутствующей паре — это уже не про права).
    let before = err_text(env.agent_exec(RUNTIME, &agent, &runtime_trade()));
    assert!(!before.contains("active runtime or owner required"), "{before}");

    env.list_axm(ALICE, &agent, 5_000);
    assert_eq!(env.nft_owner(&agent), env.market.as_str());

    // Продавец не выводит деньги и не меняет настройки.
    assert!(err_text(env.agent_exec(ALICE, &agent, &withdraw(1_000))).contains("owner required"));
    let set_pair = agent_account::ExecuteMsg::Trade(Trade::SetLimit {
        asset: agent_account::trade::AssetInput::Native(NATIVE_DENOM.into()),
        per_trade: Uint128::new(1_000),
        daily: Uint128::new(1_000),
    });
    assert!(err_text(env.agent_exec(ALICE, &agent, &set_pair)).contains("owner required"));
    // Рабочий ключ продавца больше не действует.
    let during = err_text(env.agent_exec(RUNTIME, &agent, &runtime_trade()));
    assert!(during.contains("active runtime or owner required"), "{during}");
    assert!(!env.can_read(&agent, RUNTIME));
    assert_eq!(env.balance(agent.as_str()), 1_000);

    // Снял с продажи — снова владелец, но ключ надо выдать заново,
    // если кто-то успел обратиться к сейфу, пока он был в рынке.
    env.app
        .execute_contract(
            Addr::unchecked(ALICE),
            env.market.clone(),
            &ExecuteMsg::CancelListing {
                token_id: agent.to_string(),
            },
            &[],
        )
        .unwrap();
    assert_eq!(env.nft_owner(&agent), ALICE);
    env.agent_exec(ALICE, &agent, &withdraw(100)).unwrap();
    assert_eq!(env.balance(agent.as_str()), 900);
}

#[test]
fn buyer_gets_the_whole_agent_for_axm() {
    let mut env = setup();
    let agent = env.create_agent(ALICE, 1_000);
    set_runtime(&mut env, ALICE, &agent);
    env.list_axm(ALICE, &agent, 5_000);
    let alice_before = env.balance(ALICE);

    // Не та сумма — отказ: цена могла смениться, пока сделка в пути.
    let wrong = env.app.execute_contract(
        Addr::unchecked(BOB),
        env.market.clone(),
        &ExecuteMsg::Buy {
            token_id: agent.to_string(),
        },
        &coins(4_999, NATIVE_DENOM),
    );
    assert!(err_text(wrong).contains("must match"));

    let res = env
        .app
        .execute_contract(
            Addr::unchecked(BOB),
            env.market.clone(),
            &ExecuteMsg::Buy {
                token_id: agent.to_string(),
            },
            &coins(5_000, NATIVE_DENOM),
        )
        .unwrap();
    assert!(res.has_event(
        &cosmwasm_std::Event::new("wasm").add_attribute("action", "buy")
    ));

    // 2% площадке, остальное продавцу; NFT и весь сейф — покупателю.
    assert_eq!(env.balance(ALICE), alice_before + 4_900);
    assert_eq!(env.balance(TREASURY), 100);
    assert_eq!(env.nft_owner(&agent), BOB);
    assert!(env.listing(&agent).is_none());
    assert_eq!(env.balance(agent.as_str()), 1_000);

    // Прежний владелец и его ключ не имеют прав, новый — имеет.
    assert!(!env.can_read(&agent, RUNTIME));
    assert!(err_text(env.agent_exec(ALICE, &agent, &withdraw(1))).contains("owner required"));
    let stale = err_text(env.agent_exec(RUNTIME, &agent, &runtime_trade()));
    assert!(stale.contains("active runtime or owner required"), "{stale}");
    env.agent_exec(BOB, &agent, &withdraw(1_000)).unwrap();
    assert_eq!(env.balance(agent.as_str()), 0);
    let state = env.account(&agent);
    assert_eq!(state.owner, BOB);
    assert!(state.runtime.is_none());
    assert!(state.ownership_epoch >= 1);

    // Если прежний владелец снова станет держателем, его старый ключ не
    // оживёт: он был снят при первой смене владельца.
    env.app
        .execute_contract(
            Addr::unchecked(BOB),
            env.collection.clone(),
            &agent_collection::ExecuteMsg::TransferNft {
                recipient: ALICE.into(),
                token_id: agent.to_string(),
            },
            &[],
        )
        .unwrap();
    assert!(!env.can_read(&agent, RUNTIME));
}

#[test]
fn buyer_pays_in_bartr() {
    let mut env = setup();
    let agent = env.create_agent(ALICE, 500);
    let bartr = env.bartr.to_string();
    env.list(
        ALICE,
        &agent,
        &NftHook::List {
            price: Uint128::new(10_000),
            denom: None,
            cw20: Some(bartr),
                name: None,
        },
    )
    .unwrap();

    // Монетами за лот в BARTR не купить.
    let coins_for_bartr = env.app.execute_contract(
        Addr::unchecked(BOB),
        env.market.clone(),
        &ExecuteMsg::Buy {
            token_id: agent.to_string(),
        },
        &coins(10_000, NATIVE_DENOM),
    );
    assert!(err_text(coins_for_bartr).contains("must match"));

    env.app
        .execute_contract(
            Addr::unchecked(BOB),
            env.bartr.clone(),
            &cw20::Cw20ExecuteMsg::Send {
                contract: env.market.to_string(),
                amount: Uint128::new(10_000),
                msg: to_json_binary(&TokenHook::Buy {
                    token_id: agent.to_string(),
                })
                .unwrap(),
            },
            &[],
        )
        .unwrap();
    assert_eq!(env.bartr_balance(ALICE), 9_800);
    assert_eq!(env.bartr_balance(TREASURY), 200);
    assert_eq!(env.bartr_balance(BOB), 40_000);
    assert_eq!(env.bartr_balance(env.market.as_str()), 0);
    assert_eq!(env.nft_owner(&agent), BOB);
}

#[test]
fn approve_for_a_third_party_market_freezes_the_account() {
    let mut env = setup();
    let agent = env.create_agent(ALICE, 1_000);
    set_runtime(&mut env, ALICE, &agent);
    env.app
        .execute_contract(
            Addr::unchecked(ALICE),
            env.collection.clone(),
            &agent_collection::ExecuteMsg::Approve {
                spender: "other_market".into(),
                token_id: agent.to_string(),
                expires: None,
            },
            &[],
        )
        .unwrap();
    assert!(err_text(env.agent_exec(ALICE, &agent, &withdraw(1))).contains("frozen"));
    assert!(err_text(env.agent_exec(RUNTIME, &agent, &runtime_trade())).contains("frozen"));

    env.app
        .execute_contract(
            Addr::unchecked(ALICE),
            env.collection.clone(),
            &agent_collection::ExecuteMsg::Revoke {
                spender: "other_market".into(),
                token_id: agent.to_string(),
            },
            &[],
        )
        .unwrap();
    env.agent_exec(ALICE, &agent, &withdraw(1)).unwrap();

    // Оператор на все токены владельца — то же самое.
    env.app
        .execute_contract(
            Addr::unchecked(ALICE),
            env.collection.clone(),
            &agent_collection::ExecuteMsg::ApproveAll {
                operator: "other_market".into(),
                expires: None,
            },
            &[],
        )
        .unwrap();
    assert!(err_text(env.agent_exec(ALICE, &agent, &withdraw(1))).contains("frozen"));
}

#[test]
fn only_the_seller_manages_a_listing_and_only_agent_nfts_are_accepted() {
    let mut env = setup();
    let agent = env.create_agent(ALICE, 0);
    env.list_axm(ALICE, &agent, 5_000);

    for msg in [
        ExecuteMsg::CancelListing {
            token_id: agent.to_string(),
        },
        ExecuteMsg::UpdatePrice {
            token_id: agent.to_string(),
            price: Uint128::new(1),
        },
    ] {
        let res = env
            .app
            .execute_contract(Addr::unchecked(CAROL), env.market.clone(), &msg, &[]);
        assert!(err_text(res).contains("seller required"));
    }
    env.app
        .execute_contract(
            Addr::unchecked(ALICE),
            env.market.clone(),
            &ExecuteMsg::UpdatePrice {
                token_id: agent.to_string(),
                price: Uint128::new(7_000),
            },
            &[],
        )
        .unwrap();
    assert_eq!(env.listing(&agent).unwrap().price, Uint128::new(7_000));
    let listed: ListingsResponse = env
        .app
        .wrap()
        .query_wasm_smart(
            &env.market,
            &QueryMsg::ListingsBySeller {
                seller: ALICE.into(),
                start_after: None,
                limit: None,
            },
        )
        .unwrap();
    assert_eq!(listed.listings.len(), 1);

    // Подделка ReceiveNft не от коллекции не создаёт лот.
    let fake = env.app.execute_contract(
        Addr::unchecked(CAROL),
        env.market.clone(),
        &ExecuteMsg::ReceiveNft(Cw721ReceiveMsg {
            sender: CAROL.into(),
            token_id: "fake".into(),
            msg: to_json_binary(&NftHook::List {
                price: Uint128::new(1),
                denom: Some(NATIVE_DENOM.into()),
                cw20: None,
                name: None,
            })
            .unwrap(),
        }),
        &[],
    );
    assert!(err_text(fake).contains("only agent NFTs"));

    // Валюта лота — uaxm или разрешённый CW20, и ровно одна.
    let agent2 = env.create_agent(ALICE, 0);
    for hook in [
        NftHook::List {
            price: Uint128::new(1),
            denom: Some("ujunk".into()),
            cw20: None,
                name: None,
        },
        NftHook::List {
            price: Uint128::new(1),
            denom: None,
            cw20: Some("junk_token".into()),
                name: None,
        },
        NftHook::List {
            price: Uint128::zero(),
            denom: Some(NATIVE_DENOM.into()),
            cw20: None,
                name: None,
        },
    ] {
        assert!(env.list(ALICE, &agent2, &hook).is_err());
    }
    assert_eq!(env.nft_owner(&agent2), ALICE);
}

/// Макет пула и контракта заявок SPOT: пара uaxm / CW20 по курсу,
/// который тест задаёт сам (`uaxm` за один токен).
mod spot_mock {
    use cosmwasm_std::{
        coin, to_json_binary, BankMsg, Binary, Deps, DepsMut, Env, MessageInfo, Response,
        StdResult, Uint128, WasmMsg,
    };
    use cw_storage_plus::{Item, Map};
    use serde_json::Value;

    const TOKEN: Item<String> = Item::new("token");
    /// Первый токен пары: "uaxm" или адрес CW20.
    const TOKEN1: Item<String> = Item::new("token1");
    const PRICE: Item<u128> = Item::new("price");
    const ORDERS: Map<u64, (String, u128)> = Map::new("orders");
    const NEXT: Item<u64> = Item::new("next");

    pub fn instantiate(deps: DepsMut, _: Env, _: MessageInfo, msg: Value) -> StdResult<Response> {
        TOKEN.save(deps.storage, &msg["token"].as_str().unwrap().to_string())?;
        TOKEN1.save(deps.storage, &msg["token1"].as_str().unwrap_or("uaxm").to_string())?;
        PRICE.save(deps.storage, &msg["price"].as_u64().unwrap().into())?;
        NEXT.save(deps.storage, &1)?;
        Ok(Response::new())
    }

    fn send_token(token: &str, to: &str, amount: u128) -> StdResult<WasmMsg> {
        Ok(WasmMsg::Execute {
            contract_addr: token.into(),
            msg: to_json_binary(&cw20::Cw20ExecuteMsg::Transfer {
                recipient: to.into(),
                amount: Uint128::new(amount),
            })?,
            funds: vec![],
        })
    }

    pub fn execute(deps: DepsMut, env: Env, info: MessageInfo, msg: Value) -> StdResult<Response> {
        let token = TOKEN.load(deps.storage)?;
        let price = PRICE.load(deps.storage)?;
        let sender = info.sender.to_string();
        if let Some(p) = msg.get("set_price") {
            PRICE.save(deps.storage, &p.as_u64().unwrap().into())?;
            return Ok(Response::new());
        }
        if let Some(swap) = msg.get("swap") {
            let amount: u128 = swap["input_amount"].as_str().unwrap().parse().unwrap();
            let token1 = TOKEN1.load(deps.storage)?;
            let pull = |from_token: &str| -> StdResult<WasmMsg> {
                Ok(WasmMsg::Execute {
                    contract_addr: from_token.into(),
                    msg: to_json_binary(&cw20::Cw20ExecuteMsg::TransferFrom {
                        owner: sender.clone(),
                        recipient: env.contract.address.to_string(),
                        amount: Uint128::new(amount),
                    })?,
                    funds: vec![],
                })
            };
            return Ok(if swap["input_token"] == "Token1" {
                let mut res = Response::new();
                if token1 != "uaxm" {
                    res = res.add_message(pull(&token1)?);
                }
                res.add_message(send_token(&token, &sender, amount / price)?)
                    .add_attribute("token_bought", (amount / price).to_string())
            } else {
                let res = Response::new()
                    .add_message(pull(&token)?)
                    .add_attribute("token_bought", (amount * price).to_string());
                if token1 == "uaxm" {
                    res.add_message(BankMsg::Send {
                        to_address: sender.clone(),
                        amount: vec![coin(amount * price, "uaxm")],
                    })
                } else {
                    res.add_message(send_token(&token1, &sender, amount * price)?)
                }
            });
        }
        if let Some(place) = msg.get("place_native") {
            let amount: u128 = place["amount"].as_str().unwrap().parse().unwrap();
            let id = NEXT.load(deps.storage)?;
            NEXT.save(deps.storage, &(id + 1))?;
            ORDERS.save(deps.storage, id, &(sender, amount))?;
            return Ok(Response::new().add_attribute("order_id", id.to_string()));
        }
        if let Some(exec) = msg.get("execute") {
            let id = exec["id"].as_u64().unwrap();
            let (owner, amount) = ORDERS.load(deps.storage, id)?;
            ORDERS.remove(deps.storage, id);
            return Ok(Response::new().add_message(send_token(&token, &owner, amount / price)?));
        }
        if let Some(cancel) = msg.get("cancel") {
            let id = cancel["id"].as_u64().unwrap();
            let (owner, amount) = ORDERS.load(deps.storage, id)?;
            ORDERS.remove(deps.storage, id);
            return Ok(Response::new().add_message(BankMsg::Send {
                to_address: owner,
                amount: vec![coin(amount, "uaxm")],
            }));
        }
        panic!("unexpected message {msg}");
    }

    pub fn query(_: Deps, _: Env, _: Value) -> StdResult<Binary> {
        to_json_binary(&())
    }
}

#[test]
fn track_record_profile_and_memory_move_with_the_nft() {
    use agent_account::record::TrackRecord;
    use agent_account::trade::{AssetInput, Side};
    use cosmwasm_std::Int128;

    let mut env = setup();
    let mock_id = env.app.store_code(Box::new(ContractWrapper::new(
        spot_mock::execute,
        spot_mock::instantiate,
        spot_mock::query,
    )));
    let cw20_id = env.app.store_code(cw20_code());
    let admin = Addr::unchecked("admin");
    let tok = env
        .app
        .instantiate_contract(
            cw20_id,
            admin.clone(),
            &cw20_base::msg::InstantiateMsg {
                name: "Token".into(),
                symbol: "TOK".into(),
                decimals: 6,
                initial_balances: vec![cw20::Cw20Coin {
                    address: "whale".into(),
                    amount: Uint128::new(1_000_000),
                }],
                mint: None,
                marketing: None,
            },
            &[],
            "tok",
            None,
        )
        .unwrap();
    let pool = env
        .app
        .instantiate_contract(
            mock_id,
            admin.clone(),
            &serde_json::json!({"token": tok.to_string(), "price": 10}),
            &[],
            "pool",
            None,
        )
        .unwrap();
    let orders = env
        .app
        .instantiate_contract(
            mock_id,
            admin,
            &serde_json::json!({"token": tok.to_string(), "price": 10}),
            &[],
            "orders",
            None,
        )
        .unwrap();
    for to in [&pool, &orders] {
        env.app
            .execute_contract(
                Addr::unchecked("whale"),
                tok.clone(),
                &cw20::Cw20ExecuteMsg::Transfer {
                    recipient: to.to_string(),
                    amount: Uint128::new(100_000),
                },
                &[],
            )
            .unwrap();
    }
    env.app
        .send_tokens(Addr::unchecked(CAROL), pool.clone(), &coins(5_000, NATIVE_DENOM))
        .unwrap();

    // Агент Алисы: пара uaxm/TOK, пределы, рабочий ключ, стратегия.
    let agent = env.create_agent(ALICE, 8_000);
    let trade = |msg| agent_account::ExecuteMsg::Trade(msg);
    env.agent_exec(
        ALICE,
        &agent,
        &trade(Trade::SetPair {
            pool: pool.to_string(),
            orders: orders.to_string(),
            token1: AssetInput::Native(NATIVE_DENOM.into()),
            token2: AssetInput::Cw20(tok.to_string()),
        }),
    )
    .unwrap();
    for asset in [AssetInput::Native(NATIVE_DENOM.into()), AssetInput::Cw20(tok.to_string())] {
        env.agent_exec(
            ALICE,
            &agent,
            &trade(Trade::SetLimit {
                asset,
                per_trade: Uint128::new(5_000),
                daily: Uint128::new(50_000),
            }),
        )
        .unwrap();
    }
    set_runtime(&mut env, ALICE, &agent);
    env.agent_exec(
        ALICE,
        &agent,
        &agent_account::ExecuteMsg::SetProfile {
            name: Some("Скальпер-1".into()),
            strategy_version: Some("routes-v1".into()),
            strategy_hash: Some("ab12".into()),
        },
    )
    .unwrap();

    let set_price = |env: &mut Env_, price: u64| {
        env.app
            .execute_contract(
                Addr::unchecked("admin"),
                pool.clone(),
                &serde_json::json!({ "set_price": price }),
                &[],
            )
            .unwrap();
    };
    let swap = |input, amount| {
        trade(Trade::Swap {
            pool: pool.to_string(),
            input,
            amount: Uint128::new(amount),
            min_output: Uint128::new(1),
        })
    };

    // Купил 100 TOK по 10, продал по 12: +200. Купил по 12, продал по 9: −300.
    env.agent_exec(RUNTIME, &agent, &swap(Side::Token1, 1_000)).unwrap();
    set_price(&mut env, 12);
    env.agent_exec(RUNTIME, &agent, &swap(Side::Token2, 100)).unwrap();
    env.agent_exec(RUNTIME, &agent, &swap(Side::Token1, 1_200)).unwrap();
    set_price(&mut env, 9);
    env.agent_exec(RUNTIME, &agent, &swap(Side::Token2, 100)).unwrap();

    // Заявка: 1000 uaxm по 10 → 100 TOK.
    env.agent_exec(
        RUNTIME,
        &agent,
        &trade(Trade::PlaceOrder {
            pool: pool.to_string(),
            input: Side::Token1,
            amount: Uint128::new(1_000),
            min_output: Uint128::new(1),
            expires: 0,
        }),
    )
    .unwrap();
    env.agent_exec(
        RUNTIME,
        &agent,
        &trade(Trade::ExecuteOrder {
            pool: pool.to_string(),
            id: 1,
        }),
    )
    .unwrap();

    // Агент «выучил» новое: память обновляет рабочий ключ.
    env.agent_exec(
        RUNTIME,
        &agent,
        &agent_account::ExecuteMsg::UpdateMemory {
            uri: "https://example.org/memory/1".into(),
            hash: "m1".into(),
        },
    )
    .unwrap();

    let record = |env: &Env_| -> TrackRecord {
        env.app
            .wrap()
            .query_wasm_smart(&agent, &agent_account::QueryMsg::TrackRecord {})
            .unwrap()
    };
    let before_sale = record(&env);
    let total = &before_sale.total;
    assert_eq!(total.trades, 5);
    assert_eq!(total.realized_pnl_uaxm, Int128::new(-100));
    assert_eq!(total.peak_pnl_uaxm, Int128::new(200));
    assert_eq!(total.max_drawdown_uaxm, Uint128::new(300));
    assert_eq!((total.wins, total.losses), (1, 1));
    assert_eq!(total.volume_uaxm, Uint128::new(1_000 + 1_200 + 1_200 + 900 + 1_000));
    let (_, pool_record) = &before_sale.pools[0];
    assert_eq!(pool_record.position, Uint128::new(100));
    assert_eq!(pool_record.cost_uaxm, Uint128::new(1_000));
    assert!(pool_record.open_order.is_none());

    // Продажа токена, пришедшего со стороны, прибыли не добавляет:
    // 50 TOK подарены, продано 150 по 9 — в счёт идут только 100 купленных.
    env.app
        .execute_contract(
            Addr::unchecked("whale"),
            tok.clone(),
            &cw20::Cw20ExecuteMsg::Transfer {
                recipient: agent.to_string(),
                amount: Uint128::new(50),
            },
            &[],
        )
        .unwrap();
    env.agent_exec(RUNTIME, &agent, &swap(Side::Token2, 150)).unwrap();
    let after_gift = record(&env);
    assert_eq!(after_gift.total.realized_pnl_uaxm, Int128::new(-200));
    assert_eq!(after_gift.pools[0].1.position, Uint128::zero());

    // Продажа: опыт, стратегия и память переходят к Бобу.
    env.list_axm(ALICE, &agent, 5_000);
    env.app
        .execute_contract(
            Addr::unchecked(BOB),
            env.market.clone(),
            &ExecuteMsg::Buy {
                token_id: agent.to_string(),
            },
            &coins(5_000, NATIVE_DENOM),
        )
        .unwrap();
    assert_eq!(record(&env), after_gift);
    let profile: agent_account::Profile = env
        .app
        .wrap()
        .query_wasm_smart(&agent, &agent_account::QueryMsg::Profile {})
        .unwrap();
    assert_eq!(profile.name.as_deref(), Some("Скальпер-1"));
    assert_eq!(profile.strategy_version.as_deref(), Some("routes-v1"));
    assert_eq!(profile.strategy_revision, 1);
    assert_eq!(profile.memory_hash.as_deref(), Some("m1"));
    assert_eq!(profile.memory_generation, 1);
    assert!(profile.born_at.is_some());

    // Ключ Алисы память не трогает; Боб назначает свой и учит агента дальше.
    let stale = env.agent_exec(
        RUNTIME,
        &agent,
        &agent_account::ExecuteMsg::UpdateMemory {
            uri: "x".into(),
            hash: "evil".into(),
        },
    );
    assert!(err_text(stale).contains("active runtime or owner required"));
    let expires_at = env.app.block_info().time.seconds() + 86_400;
    env.agent_exec(
        BOB,
        &agent,
        &agent_account::ExecuteMsg::SetRuntime {
            address: "bob_runtime".into(),
            expires_at,
        },
    )
    .unwrap();
    env.agent_exec(
        "bob_runtime",
        &agent,
        &agent_account::ExecuteMsg::UpdateMemory {
            uri: "https://example.org/memory/2".into(),
            hash: "m2".into(),
        },
    )
    .unwrap();
    let profile: agent_account::Profile = env
        .app
        .wrap()
        .query_wasm_smart(&agent, &agent_account::QueryMsg::Profile {})
        .unwrap();
    assert_eq!(profile.memory_generation, 2);
}

#[test]
fn route_through_three_pools_is_atomic_and_counts_as_arbitrage() {
    use agent_account::record::TrackRecord;
    use agent_account::trade::Hop;
    use agent_account::trade::{AssetInput, Side};
    use cosmwasm_std::Int128;

    let mut env = setup();
    let mock_id = env.app.store_code(Box::new(ContractWrapper::new(
        spot_mock::execute,
        spot_mock::instantiate,
        spot_mock::query,
    )));
    let cw20_id = env.app.store_code(cw20_code());
    let admin = Addr::unchecked("admin");
    let mut token = |symbol: &str| {
        env.app
            .instantiate_contract(
                cw20_id,
                admin.clone(),
                &cw20_base::msg::InstantiateMsg {
                    name: symbol.into(),
                    symbol: symbol.into(),
                    decimals: 6,
                    initial_balances: vec![cw20::Cw20Coin {
                        address: "whale".into(),
                        amount: Uint128::new(1_000_000),
                    }],
                    mint: None,
                    marketing: None,
                },
                &[],
                symbol,
                None,
            )
            .unwrap()
    };
    let a = token("AAA");
    let b = token("BBB");
    let mut pool = |token1: &str, token2: &Addr, price: u64| {
        env.app
            .instantiate_contract(
                mock_id,
                admin.clone(),
                &serde_json::json!({"token1": token1, "token": token2.to_string(), "price": price}),
                &[],
                "pool",
                None,
            )
            .unwrap()
    };
    // AXM→A по 10, A→B по 2, B→AXM по 22: круг даёт +10%.
    let p1 = pool("uaxm", &a, 10);
    let p2 = pool(a.as_str(), &b, 2);
    let p3 = pool("uaxm", &b, 22);
    for (tok, to) in [(&a, &p1), (&a, &p2), (&b, &p2), (&b, &p3)] {
        env.app
            .execute_contract(
                Addr::unchecked("whale"),
                tok.clone(),
                &cw20::Cw20ExecuteMsg::Transfer {
                    recipient: to.to_string(),
                    amount: Uint128::new(100_000),
                },
                &[],
            )
            .unwrap();
    }
    env.app
        .send_tokens(Addr::unchecked(CAROL), p3.clone(), &coins(5_000, NATIVE_DENOM))
        .unwrap();

    let agent = env.create_agent(ALICE, 5_000);
    let trade = |msg| agent_account::ExecuteMsg::Trade(msg);
    for (p, t1, t2) in [
        (&p1, AssetInput::Native(NATIVE_DENOM.into()), AssetInput::Cw20(a.to_string())),
        (&p2, AssetInput::Cw20(a.to_string()), AssetInput::Cw20(b.to_string())),
        (&p3, AssetInput::Native(NATIVE_DENOM.into()), AssetInput::Cw20(b.to_string())),
    ] {
        env.agent_exec(
            ALICE,
            &agent,
            &trade(Trade::SetPair {
                pool: p.to_string(),
                orders: "orders".into(),
                token1: t1,
                token2: t2,
            }),
        )
        .unwrap();
    }
    env.agent_exec(
        ALICE,
        &agent,
        &trade(Trade::SetLimit {
            asset: AssetInput::Native(NATIVE_DENOM.into()),
            per_trade: Uint128::new(2_000),
            daily: Uint128::new(10_000),
        }),
    )
    .unwrap();
    set_runtime(&mut env, ALICE, &agent);

    let hops = || {
        vec![
            Hop { pool: p1.to_string(), input: Side::Token1 },
            Hop { pool: p2.to_string(), input: Side::Token1 },
            Hop { pool: p3.to_string(), input: Side::Token2 },
        ]
    };
    let route = |min_return: u128| {
        trade(Trade::Route {
            hops: hops(),
            amount: Uint128::new(1_000),
            min_return: Uint128::new(min_return),
        })
    };

    // Обещано больше, чем даёт круг: откат, в сейфе ничего не изменилось.
    let too_greedy = env.agent_exec(RUNTIME, &agent, &route(1_200));
    assert!(err_text(too_greedy).contains("below min_return"));
    assert_eq!(env.balance(agent.as_str()), 5_000);

    // Цепочка, где шаг тратит не то, что купил предыдущий, отвергается.
    let broken = env.agent_exec(
        RUNTIME,
        &agent,
        &trade(Trade::Route {
            hops: vec![
                Hop { pool: p1.to_string(), input: Side::Token1 },
                Hop { pool: p3.to_string(), input: Side::Token2 },
            ],
            amount: Uint128::new(1_000),
            min_return: Uint128::new(1_001),
        }),
    );
    assert!(err_text(broken).contains("do not connect"));
    // Пул не из белого списка — отказ.
    let foreign = env.agent_exec(
        RUNTIME,
        &agent,
        &trade(Trade::Route {
            hops: vec![
                Hop { pool: p1.to_string(), input: Side::Token1 },
                Hop { pool: "elsewhere".into(), input: Side::Token1 },
            ],
            amount: Uint128::new(1_000),
            min_return: Uint128::new(1_001),
        }),
    );
    // Чужой адрес не пул разрешённого кода: маршрут отвергнут.
    assert!(foreign.is_err());

    // Круг: 1000 uaxm → 100 A → 50 B → 1100 uaxm.
    env.agent_exec(RUNTIME, &agent, &route(1_050)).unwrap();
    assert_eq!(env.balance(agent.as_str()), 5_100);
    let record: TrackRecord = env
        .app
        .wrap()
        .query_wasm_smart(&agent, &agent_account::QueryMsg::TrackRecord {})
        .unwrap();
    assert_eq!(record.total.trades, 1);
    assert_eq!(record.total.realized_pnl_uaxm, Int128::new(100));
    assert_eq!(record.total.wins, 1);
    let (key, route_record) = &record.routes[0];
    assert_eq!(key, &format!("{p1},{p2},{p3}"));
    assert_eq!(route_record.realized_pnl_uaxm, Int128::new(100));
    assert_eq!(route_record.volume_uaxm, Uint128::new(1_000));

    // Предел на сделку действует и на маршрут.
    let over = env.agent_exec(
        RUNTIME,
        &agent,
        &trade(Trade::Route {
            hops: hops(),
            amount: Uint128::new(2_001),
            min_return: Uint128::new(2_002),
        }),
    );
    assert!(err_text(over).contains("trade limit exceeded"));
}
