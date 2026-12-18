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
    Box::new(ContractWrapper::new(execute, instantiate, query).with_reply(reply))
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
            },
            &[],
        )
        .is_err());
}
