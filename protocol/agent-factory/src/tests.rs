use super::*;
use cosmwasm_std::{coins, Addr, Empty};
use cw_multi_test::{App, AppBuilder, Contract, ContractWrapper, Executor};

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
    Box::new(ContractWrapper::new(execute, instantiate, query)
            .with_reply(reply)
            .with_migrate(migrate))
}

fn setup() -> (App, Addr) {
    let mut app = AppBuilder::new().build(|router, _, storage| {
        router
            .bank
            .init_balance(storage, &Addr::unchecked("alice"), coins(5_000, "uaxm"))
            .unwrap();
    });
    let account_id = app.store_code(account_code());
    let factory_id = app.store_code(factory_code());
    let factory = app
        .instantiate_contract(
            factory_id,
            Addr::unchecked("admin"),
            &InstantiateMsg {
                account_code_id: account_id,
                registry: "registry".into(),
                admin: None,
            },
            &[],
            "agent-factory",
            None,
        )
        .unwrap();
    (app, factory)
}

fn create(app: &mut App, factory: &Addr, sender: &str, funds: &[cosmwasm_std::Coin]) -> Addr {
    let res = app
        .execute_contract(
            Addr::unchecked(sender),
            factory.clone(),
            &ExecuteMsg::CreateAccount {
                daily_limit: Uint128::new(21_000),
                registry: None,
                label: None,
                token_uri: None,
                setup: None,
            },
            funds,
        )
        .unwrap();
    let data: Addr = cosmwasm_std::from_json(res.data.unwrap()).unwrap();
    data
}

#[test]
fn user_gets_an_account_they_own_with_initial_funds() {
    let (mut app, factory) = setup();
    let account = create(&mut app, &factory, "alice", &coins(1_000, "uaxm"));

    let state: agent_account::Account = app
        .wrap()
        .query_wasm_smart(&account, &agent_account::QueryMsg::Account {})
        .unwrap();
    assert_eq!(state.owner, "alice");
    assert_eq!(state.registry, "registry");
    assert_eq!(state.daily_limit, Uint128::new(21_000));
    assert_eq!(
        app.wrap().query_balance(&account, "uaxm").unwrap().amount,
        Uint128::new(1_000)
    );
    // Без администратора: прежний владелец не заменит код после передачи.
    let info = app.wrap().query_wasm_contract_info(&account).unwrap();
    assert!(info.admin.is_none());

    // Владелец распоряжается аккаунтом напрямую, фабрика — нет.
    app.execute_contract(
        Addr::unchecked("alice"),
        account.clone(),
        &agent_account::ExecuteMsg::Withdraw {
            amount: Uint128::new(400),
        },
        &[],
    )
    .unwrap();
    assert!(app
        .execute_contract(
            factory.clone(),
            account.clone(),
            &agent_account::ExecuteMsg::Withdraw {
                amount: Uint128::new(1),
            },
            &[],
        )
        .is_err());
    assert_eq!(
        app.wrap().query_balance("alice", "uaxm").unwrap().amount,
        Uint128::new(4_400)
    );
}

#[test]
fn accounts_are_indexed_by_creator() {
    let (mut app, factory) = setup();
    let first = create(&mut app, &factory, "alice", &[]);
    let second = create(&mut app, &factory, "alice", &[]);
    let other = create(&mut app, &factory, "bob", &[]);
    assert_ne!(first, second);

    let listed: AccountsResponse = app
        .wrap()
        .query_wasm_smart(
            &factory,
            &QueryMsg::AccountsOf {
                creator: "alice".into(),
                start_after: None,
                limit: None,
            },
        )
        .unwrap();
    let mut expected = vec![first.clone(), second.clone()];
    expected.sort();
    assert_eq!(listed.accounts, expected);

    let page: AccountsResponse = app
        .wrap()
        .query_wasm_smart(
            &factory,
            &QueryMsg::AccountsOf {
                creator: "alice".into(),
                start_after: Some(expected[0].to_string()),
                limit: Some(10),
            },
        )
        .unwrap();
    assert_eq!(page.accounts, vec![expected[1].clone()]);

    let creator: Option<Addr> = app
        .wrap()
        .query_wasm_smart(
            &factory,
            &QueryMsg::CreatorOf {
                account: other.to_string(),
            },
        )
        .unwrap();
    assert_eq!(creator, Some(Addr::unchecked("bob")));
    let stranger: Option<Addr> = app
        .wrap()
        .query_wasm_smart(
            &factory,
            &QueryMsg::CreatorOf {
                account: "registry".into(),
            },
        )
        .unwrap();
    assert!(stranger.is_none());
    let count: u64 = app
        .wrap()
        .query_wasm_smart(&factory, &QueryMsg::Count {})
        .unwrap();
    assert_eq!(count, 3);
}

#[test]
fn only_admin_updates_config_and_labels_are_checked() {
    let (mut app, factory) = setup();
    let update = ExecuteMsg::UpdateConfig {
        account_code_id: None,
        registry: Some("registry2".into()),
        admin: None,
        collection: None,
    };
    assert!(app
        .execute_contract(Addr::unchecked("alice"), factory.clone(), &update, &[])
        .is_err());
    app.execute_contract(Addr::unchecked("admin"), factory.clone(), &update, &[])
        .unwrap();
    let account = create(&mut app, &factory, "alice", &[]);
    let state: agent_account::Account = app
        .wrap()
        .query_wasm_smart(&account, &agent_account::QueryMsg::Account {})
        .unwrap();
    assert_eq!(state.registry, "registry2");

    assert!(app
        .execute_contract(
            Addr::unchecked("alice"),
            factory.clone(),
            &ExecuteMsg::CreateAccount {
                daily_limit: Uint128::new(1),
                registry: None,
                label: Some("  ".into()),
                token_uri: None,
                setup: None,
            },
            &[],
        )
        .is_err());
}

fn full_setup(expires_at: u64, runtime_funds: u128) -> AccountSetup {
    AccountSetup {
        pairs: vec![PairSetup {
            pool: "pool".into(),
            orders: "orders".into(),
            token1: AssetInput::Native("uaxm".into()),
            token2: AssetInput::Cw20("ausd".into()),
        }],
        limits: vec![LimitSetup {
            asset: AssetInput::Native("uaxm".into()),
            per_trade: Uint128::new(5),
            daily: Uint128::new(20),
        }],
        runtime: Some(RuntimeSetup {
            address: "service-key".into(),
            expires_at,
        }),
        runtime_funds: Uint128::new(runtime_funds),
    }
}

fn create_ready(
    app: &mut App,
    factory: &Addr,
    setup: AccountSetup,
    funds: u128,
) -> Result<Addr, String> {
    app.execute_contract(
        Addr::unchecked("alice"),
        factory.clone(),
        &ExecuteMsg::CreateAccount {
            daily_limit: Uint128::new(1),
            registry: None,
            label: None,
            token_uri: None,
            setup: Some(setup),
        },
        &coins(funds, "uaxm"),
    )
    .map(|r| cosmwasm_std::from_json(r.data.unwrap()).unwrap())
    .map_err(|e| format!("{e:#}"))
}

/// Одна подпись: агент создан, настроен, включён и пополнен.
#[test]
fn one_signature_creates_a_working_agent() {
    // С коллекцией, как в основной сети: сейф принадлежит держателю NFT.
    let (mut app, factory) = setup();
    let collection_code = app.store_code(Box::new(ContractWrapper::new(
        agent_collection::execute,
        agent_collection::instantiate,
        agent_collection::query,
    )));
    let collection = app
        .instantiate_contract(
            collection_code,
            Addr::unchecked("admin"),
            &agent_collection::InstantiateMsg {
                name: "Agents".into(),
                symbol: "AGENT".into(),
                minter: factory.to_string(),
            },
            &[],
            "collection",
            None,
        )
        .unwrap();
    app.execute_contract(
        Addr::unchecked("admin"),
        factory.clone(),
        &ExecuteMsg::UpdateConfig {
            account_code_id: None,
            registry: None,
            admin: None,
            collection: Some(collection.into_string()),
        },
        &[],
    )
    .unwrap();
    let until = app.block_info().time.seconds() + 1_000;
    let vault = create_ready(&mut app, &factory, full_setup(until, 900), 1_000).unwrap();

    let balance = |app: &App, who: &str| {
        app.wrap().query_balance(who, "uaxm").unwrap().amount.u128()
    };
    assert_eq!(balance(&app, vault.as_str()), 100);
    assert_eq!(balance(&app, "service-key"), 900);
    let state: agent_account::Account = app
        .wrap()
        .query_wasm_smart(&vault, &agent_account::QueryMsg::Account {})
        .unwrap();
    assert_eq!(state.owner, "alice");
    assert_eq!(state.ownership_epoch, 0);
    let key = state.runtime.unwrap();
    assert_eq!((key.address.as_str(), key.expires_at), ("service-key", until));
    let policy: agent_account::trade::Policy = app
        .wrap()
        .query_wasm_smart(&vault, &agent_account::QueryMsg::TradePolicy {})
        .unwrap();
    assert_eq!(policy.pairs.len(), 1);
    assert_eq!(policy.limits.len(), 1);

    // Пополнение и продление — тоже одна подпись, и только владельца.
    let msg = agent_account::ExecuteMsg::Setup(agent_account::Setup {
        runtime_funds: Uint128::new(250),
        ..Default::default()
    });
    let funds = coins(300, "uaxm");
    for thief in ["service-key", "bob"] {
        assert!(app
            .execute_contract(Addr::unchecked(thief), vault.clone(), &msg, &[])
            .is_err());
    }
    app.execute_contract(Addr::unchecked("alice"), vault.clone(), &msg, &funds)
        .unwrap();
    assert_eq!(balance(&app, vault.as_str()), 150);
    assert_eq!(balance(&app, "service-key"), 1_150);

    // Срок вышел: на чужой уже ключ деньги не уходят.
    app.update_block(|b| b.time = b.time.plus_seconds(1_000));
    assert!(app
        .execute_contract(Addr::unchecked("alice"), vault, &msg, &funds)
        .is_err());
}

/// Не хватило монет или настройка неверна — не создаётся ничего.
#[test]
fn a_bad_setup_leaves_nothing_behind() {
    let (mut app, factory) = setup();
    let now = app.block_info().time.seconds();
    assert!(create_ready(&mut app, &factory, full_setup(now + 9, 1_001), 1_000).is_err());
    assert!(create_ready(&mut app, &factory, full_setup(now, 900), 1_000).is_err());
    let mut no_key = full_setup(now + 9, 900);
    no_key.runtime = None;
    assert!(create_ready(&mut app, &factory, no_key, 1_000).is_err());
    assert_eq!(
        app.wrap().query_balance("alice", "uaxm").unwrap().amount,
        Uint128::new(5_000)
    );
    let count: u64 = app
        .wrap()
        .query_wasm_smart(&factory, &QueryMsg::Count {})
        .unwrap();
    assert_eq!(count, 0);
}

/// Прежний код сейфа не знает поля `setup`: без него тело то же, что раньше.
#[test]
fn old_account_code_gets_the_old_message() {
    let msg = AccountInstantiate {
        registry: "r".into(),
        daily_limit: Uint128::new(1),
        owner: None,
        collection: None,
        setup: None,
    };
    assert_eq!(
        String::from_utf8(to_json_binary(&msg).unwrap().to_vec()).unwrap(),
        r#"{"registry":"r","daily_limit":"1","owner":null,"collection":null}"#
    );
}
