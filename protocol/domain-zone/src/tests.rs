use super::*;
use cosmwasm_std::testing::{mock_dependencies, mock_env, mock_info, MockApi, MockQuerier, MockStorage};
use cosmwasm_std::{coin, from_json, CosmosMsg, OwnedDeps};

type TestDeps = OwnedDeps<MockStorage, MockApi, MockQuerier>;

const BASE: u128 = 1_000_000_000; // 1000 AXM за год
const FOUR: u128 = 10_000_000_000;
const SHORT: u128 = 100_000_000_000;
const GRACE: u64 = 30 * 24 * 60 * 60;

fn setup() -> TestDeps {
    let mut deps = mock_dependencies();
    instantiate(
        deps.as_mut(),
        mock_env(),
        mock_info("deployer", &[]),
        InstantiateMsg {
            admin: Some("admin".into()),
            zone: "axm".into(),
            denom: "uaxm".into(),
            treasury: "treasury".into(),
            prices: Prices {
                short: SHORT.into(),
                four: FOUR.into(),
                base: BASE.into(),
            },
            grace_seconds: GRACE,
            max_years: 10,
        },
    )
    .unwrap();
    deps
}

fn at(seconds: u64) -> Env {
    let mut env = mock_env();
    env.block.time = env.block.time.plus_seconds(seconds);
    env.block.height += seconds / 5;
    env
}

fn exec(deps: &mut TestDeps, env: Env, sender: &str, funds: &[Coin], msg: ExecuteMsg) -> StdResult<Response> {
    execute(deps.as_mut(), env, mock_info(sender, funds), msg)
}

fn register(deps: &mut TestDeps, env: Env, sender: &str, name: &str, years: u64, amount: u128) -> StdResult<Response> {
    exec(
        deps,
        env,
        sender,
        &[coin(amount, "uaxm")],
        ExecuteMsg::Register {
            name: name.into(),
            years,
            owner: None,
            records: None,
        },
    )
}

fn q<T: cosmwasm_schema::serde::de::DeserializeOwned>(deps: &TestDeps, env: Env, msg: QueryMsg) -> StdResult<T> {
    query(deps.as_ref(), env, msg).map(|b| from_json(b).unwrap())
}

fn resolve_at(deps: &TestDeps, env: Env, name: &str) -> Option<Resolution> {
    q(deps, env, QueryMsg::Resolve { name: name.into() }).unwrap()
}

fn endpoint(path: &str) -> Endpoint {
    Endpoint {
        host: "agent.example.org".into(),
        path: path.into(),
    }
}

fn records(address: Option<&str>, path: &str) -> RecordsInput {
    RecordsInput {
        address: address.map(Into::into),
        endpoint: Some(endpoint(path)),
        texts: BTreeMap::from([("telegram".to_string(), "@agent".to_string())]),
    }
}

#[test]
fn registration_is_paid_exactly_and_goes_to_treasury() {
    let mut deps = setup();
    // Цена по длине метки.
    let price: Coin = q(&deps, mock_env(), QueryMsg::Price { name: "abc".into(), years: 2 }).unwrap();
    assert_eq!(price, coin(2 * SHORT, "uaxm"));
    let price: Coin = q(&deps, mock_env(), QueryMsg::Price { name: "abcd.axm".into(), years: 1 }).unwrap();
    assert_eq!(price, coin(FOUR, "uaxm"));

    // Недоплата, переплата, чужая монета, без монет — отказ.
    for funds in [
        vec![coin(BASE - 1, "uaxm")],
        vec![coin(BASE + 1, "uaxm")],
        vec![coin(BASE, "uatom")],
        vec![],
        vec![coin(BASE, "uaxm"), coin(1, "uatom")],
    ] {
        let msg = ExecuteMsg::Register { name: "agent".into(), years: 1, owner: None, records: None };
        assert!(exec(&mut deps, mock_env(), "alice", &funds, msg).is_err());
    }

    let res = register(&mut deps, mock_env(), "alice", "agent", 1, BASE).unwrap();
    assert_eq!(
        res.messages[0].msg,
        CosmosMsg::Bank(BankMsg::Send {
            to_address: "treasury".into(),
            amount: vec![coin(BASE, "uaxm")]
        })
    );
    let err = register(&mut deps, mock_env(), "bob", "agent.axm", 1, BASE).unwrap_err();
    assert!(err.to_string().contains("already registered"));

    let r = resolve_at(&deps, mock_env(), "agent.axm").unwrap();
    assert_eq!(r.name, "agent.axm");
    assert_eq!(r.owner, Addr::unchecked("alice"));
    assert_eq!(r.address, Addr::unchecked("alice"));
    assert_eq!(r.expires, mock_env().block.time.plus_seconds(YEAR));
}

#[test]
fn expiry_grace_and_reregistration() {
    let mut deps = setup();
    register(&mut deps, mock_env(), "alice", "agent", 1, BASE).unwrap();
    exec(&mut deps, mock_env(), "alice", &[], ExecuteMsg::SetSubdomain {
        parent: "agent".into(), label: "bot".into(), owner: "carol".into(),
    }).unwrap();

    // Истёк: не резолвится, но в льготный период занят.
    let grace = at(YEAR + 1);
    assert_eq!(resolve_at(&deps, grace.clone(), "agent"), None);
    assert_eq!(resolve_at(&deps, grace.clone(), "bot.agent"), None);
    let info: DomainInfo = q(&deps, grace.clone(), QueryMsg::Domain { name: "agent".into() }).unwrap();
    assert_eq!(info.state, DomainState::Grace);
    assert!(register(&mut deps, grace.clone(), "bob", "agent", 1, BASE).is_err());
    // Продлить в льготный период может только владелец.
    let renew = ExecuteMsg::Renew { name: "agent".into(), years: 1 };
    assert!(exec(&mut deps, grace.clone(), "bob", &[coin(BASE, "uaxm")], renew.clone()).is_err());
    exec(&mut deps, grace.clone(), "alice", &[coin(BASE, "uaxm")], renew).unwrap();
    let r = resolve_at(&deps, grace.clone(), "agent").unwrap();
    assert_eq!(r.expires, mock_env().block.time.plus_seconds(2 * YEAR));
    // Поддомен пережил продление.
    assert!(resolve_at(&deps, grace, "bot.agent").is_some());

    // После льготного периода имя свободно, новая регистрация стирает старое.
    let later = at(2 * YEAR + GRACE + 1);
    let info: DomainInfo = q(&deps, later.clone(), QueryMsg::Domain { name: "agent".into() }).unwrap();
    assert_eq!(info.state, DomainState::Available);
    register(&mut deps, later.clone(), "bob", "agent", 1, BASE).unwrap();
    let r = resolve_at(&deps, later.clone(), "agent").unwrap();
    assert_eq!(r.owner, Addr::unchecked("bob"));
    assert_eq!(resolve_at(&deps, later.clone(), "bot.agent"), None);
    let alice: TokensResponse = q(&deps, later.clone(), QueryMsg::Tokens { owner: "alice".into(), start_after: None, limit: None }).unwrap();
    assert!(alice.tokens.is_empty());
    let bob: TokensResponse = q(&deps, later, QueryMsg::Tokens { owner: "bob".into(), start_after: None, limit: None }).unwrap();
    assert_eq!(bob.tokens, vec!["agent".to_string()]);
}

#[test]
fn renewal_is_capped_by_max_years() {
    let mut deps = setup();
    register(&mut deps, mock_env(), "alice", "agent", 9, 9 * BASE).unwrap();
    let renew = |years| ExecuteMsg::Renew { name: "agent".into(), years };
    assert!(exec(&mut deps, mock_env(), "bob", &[coin(2 * BASE, "uaxm")], renew(2)).is_err());
    // Продлить чужое имя можно — платит продлевающий.
    exec(&mut deps, mock_env(), "bob", &[coin(BASE, "uaxm")], renew(1)).unwrap();
    assert!(register(&mut deps, mock_env(), "carol", "other", 11, 11 * BASE).is_err());
}

#[test]
fn records_subdomains_and_primary_name() {
    let mut deps = setup();
    register(&mut deps, mock_env(), "alice", "team", 1, FOUR).unwrap();
    let set = |name: &str, r| ExecuteMsg::SetRecords { name: name.into(), records: r };

    assert!(exec(&mut deps, mock_env(), "bob", &[], set("team", records(None, "/v1"))).is_err());
    exec(&mut deps, mock_env(), "alice", &[], set("team", records(Some("wallet"), "/v1"))).unwrap();
    let r = resolve_at(&deps, mock_env(), "team").unwrap();
    assert_eq!(r.address, Addr::unchecked("wallet"));
    assert_eq!(r.endpoint, Some(endpoint("/v1")));
    assert_eq!(r.texts["telegram"], "@agent");

    // Поддомен для агента: управляет его владелец и владелец родителя.
    exec(&mut deps, mock_env(), "alice", &[], ExecuteMsg::SetSubdomain {
        parent: "team.axm".into(), label: "bot1".into(), owner: "agent1".into(),
    }).unwrap();
    assert!(exec(&mut deps, mock_env(), "bob", &[], ExecuteMsg::SetSubdomain {
        parent: "team".into(), label: "bot2".into(), owner: "bob".into(),
    }).is_err());
    exec(&mut deps, mock_env(), "agent1", &[], set("bot1.team", records(None, "/bot1"))).unwrap();
    let r = resolve_at(&deps, mock_env(), "bot1.team.axm").unwrap();
    assert_eq!((r.owner.as_str(), r.address.as_str()), ("agent1", "agent1"));
    assert_eq!(r.endpoint, Some(endpoint("/bot1")));
    let subs: Vec<SubdomainInfo> = q(&deps, mock_env(), QueryMsg::Subdomains { parent: "team".into(), start_after: None, limit: None }).unwrap();
    assert_eq!(subs.len(), 1);
    assert_eq!(subs[0].name, "bot1.team.axm");

    // Основное имя: только то, что указывает на отправителя.
    let primary = |name: &str| ExecuteMsg::SetPrimary { name: Some(name.into()) };
    assert!(exec(&mut deps, mock_env(), "alice", &[], primary("team")).is_err());
    exec(&mut deps, mock_env(), "wallet", &[], primary("team")).unwrap();
    exec(&mut deps, mock_env(), "agent1", &[], primary("bot1.team")).unwrap();
    let p: Option<String> = q(&deps, mock_env(), QueryMsg::Primary { address: "agent1".into() }).unwrap();
    assert_eq!(p.as_deref(), Some("bot1.team.axm"));

    // Родитель отбирает поддомен — обратный поиск агента пропадает.
    exec(&mut deps, mock_env(), "alice", &[], ExecuteMsg::RemoveSubdomain { parent: "team".into(), label: "bot1".into() }).unwrap();
    assert_eq!(resolve_at(&deps, mock_env(), "bot1.team"), None);
    let p: Option<String> = q(&deps, mock_env(), QueryMsg::Primary { address: "agent1".into() }).unwrap();
    assert_eq!(p, None);
    let p: Option<String> = q(&deps, mock_env(), QueryMsg::Primary { address: "wallet".into() }).unwrap();
    assert_eq!(p.as_deref(), Some("team.axm"));
}

#[test]
fn cw721_sale_through_marketplace_cleans_up_for_buyer() {
    let mut deps = setup();
    register(&mut deps, mock_env(), "alice", "agent", 1, BASE).unwrap();
    exec(&mut deps, mock_env(), "alice", &[], ExecuteMsg::SetRecords { name: "agent".into(), records: records(Some("alicewallet"), "/v1") }).unwrap();
    exec(&mut deps, mock_env(), "alice", &[], ExecuteMsg::SetSubdomain { parent: "agent".into(), label: "x".into(), owner: "alice".into() }).unwrap();

    let owner: OwnerOfResponse = q(&deps, mock_env(), QueryMsg::OwnerOf { token_id: "agent".into(), include_expired: None }).unwrap();
    assert_eq!(owner.owner, "alice");

    // Маркетплейс без разрешения перевести не может.
    let transfer = ExecuteMsg::TransferNft { recipient: "bob".into(), token_id: "agent".into() };
    assert!(exec(&mut deps, mock_env(), "market", &[], transfer.clone()).is_err());
    exec(&mut deps, mock_env(), "alice", &[], ExecuteMsg::Approve {
        spender: "market".into(), token_id: "agent".into(), expires: Some(Expiration::AtTime(at(3600).block.time)),
    }).unwrap();
    // Просроченное разрешение не работает.
    assert!(exec(&mut deps, at(7200), "market", &[], transfer.clone()).is_err());
    exec(&mut deps, mock_env(), "market", &[], transfer.clone()).unwrap();

    let r = resolve_at(&deps, mock_env(), "agent").unwrap();
    assert_eq!(r.owner, Addr::unchecked("bob"));
    // Кошелёк продавца в записи сброшен, адрес сервиса сохранён, поддомены продавца удалены.
    assert_eq!(r.address, Addr::unchecked("bob"));
    assert_eq!(r.endpoint, Some(endpoint("/v1")));
    assert_eq!(resolve_at(&deps, mock_env(), "x.agent"), None);
    let owner: OwnerOfResponse = q(&deps, mock_env(), QueryMsg::OwnerOf { token_id: "agent".into(), include_expired: None }).unwrap();
    assert!(owner.approvals.is_empty());
    // Разрешение отозвано, продавец больше не управляет.
    assert!(exec(&mut deps, mock_env(), "market", &[], transfer).is_err());
    assert!(exec(&mut deps, mock_env(), "alice", &[], ExecuteMsg::SetRecords { name: "agent".into(), records: records(None, "/v2") }).is_err());

    // Оператор на все токены владельца.
    exec(&mut deps, mock_env(), "bob", &[], ExecuteMsg::ApproveAll { operator: "market".into(), expires: None }).unwrap();
    let res = exec(&mut deps, mock_env(), "market", &[], ExecuteMsg::SendNft {
        contract: "escrow".into(), token_id: "agent".into(), msg: Binary::from(b"{}".as_slice()),
    }).unwrap();
    assert_eq!(res.messages.len(), 1);
    let tokens: TokensResponse = q(&deps, mock_env(), QueryMsg::Tokens { owner: "escrow".into(), start_after: None, limit: None }).unwrap();
    assert_eq!(tokens.tokens, vec!["agent".to_string()]);
    let info: AllNftInfoResponse = q(&deps, mock_env(), QueryMsg::AllNftInfo { token_id: "agent".into(), include_expired: None }).unwrap();
    assert_eq!(info.info.extension.name, "agent.axm");
    let count: NumTokensResponse = q(&deps, mock_env(), QueryMsg::NumTokens {}).unwrap();
    assert_eq!(count.count, 1);

    // Истёкшее имя нельзя продать.
    let late = at(YEAR + 1);
    assert!(exec(&mut deps, late.clone(), "escrow", &[], ExecuteMsg::TransferNft { recipient: "carol".into(), token_id: "agent".into() }).is_err());
    let count: NumTokensResponse = q(&deps, late, QueryMsg::NumTokens {}).unwrap();
    assert_eq!(count.count, 0);
}

#[test]
fn reserved_names_and_admin() {
    let mut deps = setup();
    assert!(exec(&mut deps, mock_env(), "alice", &[], ExecuteMsg::Reserve { names: vec!["axiome".into()] }).is_err());
    exec(&mut deps, mock_env(), "admin", &[], ExecuteMsg::Reserve { names: vec!["axiome".into(), "crossfi".into()] }).unwrap();
    let info: DomainInfo = q(&deps, mock_env(), QueryMsg::Domain { name: "axiome".into() }).unwrap();
    assert_eq!(info.state, DomainState::Reserved);
    assert!(register(&mut deps, mock_env(), "alice", "axiome", 1, BASE).unwrap_err().to_string().contains("reserved"));
    // Администратор выдаёт резерв владельцу бренда.
    exec(&mut deps, mock_env(), "admin", &[coin(BASE, "uaxm")], ExecuteMsg::Register {
        name: "axiome".into(), years: 1, owner: Some("axiometeam".into()), records: None,
    }).unwrap();
    assert_eq!(resolve_at(&deps, mock_env(), "axiome").unwrap().owner, Addr::unchecked("axiometeam"));

    exec(&mut deps, mock_env(), "admin", &[], ExecuteMsg::UpdateConfig {
        treasury: None, prices: Some(Prices { short: 0u128.into(), four: 0u128.into(), base: 0u128.into() }), grace_seconds: None, max_years: None,
    }).unwrap();
    // Бесплатно — без монет; монеты при нулевой цене отклоняются.
    assert!(register(&mut deps, mock_env(), "alice", "free", 1, 1).is_err());
    exec(&mut deps, mock_env(), "alice", &[], ExecuteMsg::Register { name: "free".into(), years: 1, owner: None, records: None }).unwrap();

    // Отказ от администратора необратим.
    exec(&mut deps, mock_env(), "admin", &[], ExecuteMsg::UpdateAdmin { admin: None }).unwrap();
    assert!(exec(&mut deps, mock_env(), "admin", &[], ExecuteMsg::Reserve { names: vec!["x".into()] }).is_err());
}

#[test]
fn rejects_malformed_names_and_records() {
    let config = CONFIG.load(setup().as_ref().storage).unwrap();
    for name in ["", "DEMO", "-demo", "demo-", "a.b.c", "a.b.c.axm", "домен", "xn--80ak6aa92e", "ab--cd", &"a".repeat(64), "demo.", ".demo"] {
        assert!(parse_name(&config, name).is_err(), "{name}");
    }
    assert_eq!(parse_name(&config, "demo.axm").unwrap(), ("demo", None));
    assert_eq!(parse_name(&config, "bot.demo").unwrap(), ("demo", Some("bot")));
    assert_eq!(parse_name(&config, "a-b").unwrap(), ("a-b", None));

    let mut deps = setup();
    register(&mut deps, mock_env(), "alice", "demo", 1, FOUR).unwrap();
    let mut bad = vec![];
    for host in ["localhost", "127.0.0.1", "example.org:443", "user@example.org"] {
        bad.push(RecordsInput { address: None, endpoint: Some(Endpoint { host: host.into(), path: "/".into() }), texts: BTreeMap::new() });
    }
    for path in ["", "//outside.example", "/?token=secret", "/\r\n"] {
        bad.push(RecordsInput { address: None, endpoint: Some(endpoint(path)), texts: BTreeMap::new() });
    }
    bad.push(RecordsInput { address: None, endpoint: None, texts: BTreeMap::from([("Bad Key".into(), "v".into())]) });
    bad.push(RecordsInput { address: None, endpoint: None, texts: BTreeMap::from([("k".into(), "line\nbreak".into())]) });
    bad.push(RecordsInput { address: None, endpoint: None, texts: (0..17).map(|i| (format!("k{i}"), "v".into())).collect() });
    for records in bad {
        assert!(exec(&mut deps, mock_env(), "alice", &[], ExecuteMsg::SetRecords { name: "demo".into(), records }).is_err());
    }
    // Монеты на бесплатных операциях не принимаются.
    assert!(exec(&mut deps, mock_env(), "alice", &[coin(1, "uaxm")], ExecuteMsg::SetPrimary { name: None }).is_err());
}
