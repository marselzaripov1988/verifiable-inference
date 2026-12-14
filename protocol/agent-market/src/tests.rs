//! Продажа агента целиком: фабрика → коллекция → сейф → рынок, и попытки
//! продавца забрать что-то из сейфа, пока агент на продаже.

use super::*;
use agent_account::trade::Execute as Trade;
use cosmwasm_std::{coins, Addr, Empty};
use cw_multi_test::{App, AppBuilder, AppResponse, Contract, ContractWrapper, Executor};

const ALICE: &str = "alice";
const BOB: &str = "bob";
const CAROL: &str = "carol";
const RUNTIME: &str = "runtime";
const TREASURY: &str = "treasury";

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
    Box::new(ContractWrapper::new(
        agent_account::execute,
        agent_account::instantiate,
        agent_account::query,
    ))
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

struct Env_ {
    app: App,
    factory: Addr,
    collection: Addr,
    market: Addr,
    bartr: Addr,
}

fn setup() -> Env_ {
    let mut app = AppBuilder::new().build(|router, _, storage| {
        for who in [ALICE, BOB, CAROL] {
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
    fn create_agent(&mut self, owner: &str, deposit: u128) -> Addr {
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

    fn nft_owner(&self, agent: &Addr) -> String {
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

    fn account(&self, agent: &Addr) -> agent_account::Account {
        self.app
            .wrap()
            .query_wasm_smart(agent, &agent_account::QueryMsg::Account {})
            .unwrap()
    }

    fn can_read(&self, agent: &Addr, who: &str) -> bool {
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

    fn balance(&self, who: &str) -> u128 {
        self.app
            .wrap()
            .query_balance(who, NATIVE_DENOM)
            .unwrap()
            .amount
            .u128()
    }

    fn bartr_balance(&self, who: &str) -> u128 {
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

    fn agent_exec(
        &mut self,
        sender: &str,
        agent: &Addr,
        msg: &agent_account::ExecuteMsg,
    ) -> anyhow::Result<AppResponse> {
        self.app
            .execute_contract(Addr::unchecked(sender), agent.clone(), msg, &[])
    }

    fn list(&mut self, seller: &str, agent: &Addr, hook: &NftHook) -> anyhow::Result<AppResponse> {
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

    fn list_axm(&mut self, seller: &str, agent: &Addr, price: u128) {
        self.list(
            seller,
            agent,
            &NftHook::List {
                price: Uint128::new(price),
                denom: Some(NATIVE_DENOM.into()),
                cw20: None,
            },
        )
        .unwrap();
    }

    fn listing(&self, agent: &Addr) -> Option<Listing> {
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

fn set_runtime(env: &mut Env_, owner: &str, agent: &Addr) {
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

fn err_text(res: anyhow::Result<AppResponse>) -> String {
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
        },
        NftHook::List {
            price: Uint128::new(1),
            denom: None,
            cw20: Some("junk_token".into()),
        },
        NftHook::List {
            price: Uint128::zero(),
            denom: Some(NATIVE_DENOM.into()),
            cw20: None,
        },
    ] {
        assert!(env.list(ALICE, &agent2, &hook).is_err());
    }
    assert_eq!(env.nft_owner(&agent2), ALICE);
}
