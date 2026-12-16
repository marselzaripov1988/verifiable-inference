//! Рейтинг и турниры. Агенты здесь — заглушки, чей `track_record` задаёт
//! тест; совместимость с настоящим сейфом проверяет отдельный тест.

use super::*;
use cosmwasm_std::{coins, Addr, Empty};
use cw_multi_test::{App, AppBuilder, AppResponse, Contract, ContractWrapper, Executor};
use serde_json::{json, Value};

const ADMIN: &str = "admin";
const TREASURY: &str = "treasury";
const OFFICIAL: &str = "official_pool";
const OFFICIAL2: &str = "official_pool_2";
const OWN_POOL: &str = "own_pool";

mod agent_mock {
    use cosmwasm_std::{to_json_binary, Binary, Deps, DepsMut, Env, MessageInfo, Response, StdResult};
    use cw_storage_plus::Item;
    use serde_json::Value;

    const RECORD: Item<Value> = Item::new("record");

    pub fn instantiate(deps: DepsMut, _: Env, _: MessageInfo, msg: Value) -> StdResult<Response> {
        RECORD.save(deps.storage, &msg)?;
        Ok(Response::new())
    }

    /// Тест подменяет послужной список целиком.
    pub fn execute(deps: DepsMut, _: Env, _: MessageInfo, msg: Value) -> StdResult<Response> {
        RECORD.save(deps.storage, &msg)?;
        Ok(Response::new())
    }

    pub fn query(deps: Deps, _: Env, _: Value) -> StdResult<Binary> {
        to_json_binary(&RECORD.load(deps.storage)?)
    }
}

/// pools: (пул, сделки, PnL); routes: (ключ, сделки, PnL).
fn record(drawdown: u128, pools: &[(&str, u64, i128)], routes: &[(&str, u64, i128)]) -> Value {
    let entry = |trades: &u64, pnl: &i128| json!({"trades": trades, "realized_pnl_uaxm": pnl.to_string()});
    json!({
        "total": {"max_drawdown_uaxm": drawdown.to_string()},
        "pools": pools.iter().map(|(p, t, pnl)| json!([p, entry(t, pnl)])).collect::<Vec<_>>(),
        "routes": routes.iter().map(|(k, t, pnl)| json!([k, entry(t, pnl)])).collect::<Vec<_>>(),
    })
}

struct T {
    app: App,
    league: Addr,
    collection: Addr,
    mock_id: u64,
}

fn setup() -> T {
    let mut app = AppBuilder::new().build(|router, _, storage| {
        for who in [ADMIN, "alice", "bob", "carol", "dave"] {
            router
                .bank
                .init_balance(storage, &Addr::unchecked(who), coins(10_000, NATIVE_DENOM))
                .unwrap();
        }
    });
    let collection_id = app.store_code(Box::new(ContractWrapper::new(
        agent_collection::execute,
        agent_collection::instantiate,
        agent_collection::query,
    )) as Box<dyn Contract<Empty>>);
    let league_id = app.store_code(Box::new(ContractWrapper::new(execute, instantiate, query)));
    let mock_id = app.store_code(Box::new(ContractWrapper::new(
        agent_mock::execute,
        agent_mock::instantiate,
        agent_mock::query,
    )));
    let collection = app
        .instantiate_contract(
            collection_id,
            Addr::unchecked(ADMIN),
            &agent_collection::InstantiateMsg {
                name: "agents".into(),
                symbol: "AGENT".into(),
                minter: ADMIN.into(),
            },
            &[],
            "collection",
            None,
        )
        .unwrap();
    let league = app
        .instantiate_contract(
            league_id,
            Addr::unchecked(ADMIN),
            &InstantiateMsg {
                collection: collection.to_string(),
                pools: vec![OFFICIAL.into(), OFFICIAL2.into()],
                confidence_trades: 10,
                treasury: TREASURY.into(),
                admin: None,
            },
            &[],
            "league",
            None,
        )
        .unwrap();
    T {
        app,
        league,
        collection,
        mock_id,
    }
}

impl T {
    /// Агент-заглушка с NFT у `owner`.
    fn agent(&mut self, owner: &str, rec: Value) -> Addr {
        let agent = self
            .app
            .instantiate_contract(self.mock_id, Addr::unchecked(ADMIN), &rec, &[], "agent", None)
            .unwrap();
        self.mint(owner, &agent);
        agent
    }

    fn mint(&mut self, owner: &str, agent: &Addr) {
        self.app
            .execute_contract(
                Addr::unchecked(ADMIN),
                self.collection.clone(),
                &agent_collection::ExecuteMsg::Mint {
                    token_id: agent.to_string(),
                    owner: owner.into(),
                    token_uri: None,
                    extension: None,
                },
                &[],
            )
            .unwrap();
    }

    fn set_record(&mut self, agent: &Addr, rec: Value) {
        self.app
            .execute_contract(Addr::unchecked(ADMIN), agent.clone(), &rec, &[])
            .unwrap();
    }

    fn exec(&mut self, who: &str, msg: &ExecuteMsg, fee: u128) -> anyhow::Result<AppResponse> {
        let funds = if fee == 0 { vec![] } else { coins(fee, NATIVE_DENOM) };
        self.app
            .execute_contract(Addr::unchecked(who), self.league.clone(), msg, &funds)
    }

    fn q<R: serde::de::DeserializeOwned>(&self, msg: &QueryMsg) -> R {
        self.app.wrap().query_wasm_smart(&self.league, msg).unwrap()
    }

    fn balance(&self, who: &str) -> u128 {
        self.app.wrap().query_balance(who, NATIVE_DENOM).unwrap().amount.u128()
    }

    fn now(&self) -> u64 {
        self.app.block_info().time.seconds()
    }

    fn wait(&mut self, seconds: u64) {
        self.app.update_block(|b| {
            b.time = b.time.plus_seconds(seconds);
            b.height += 1;
        });
    }

    fn transfer(&mut self, from: &str, to: &str, agent: &Addr) {
        self.app
            .execute_contract(
                Addr::unchecked(from),
                self.collection.clone(),
                &agent_collection::ExecuteMsg::TransferNft {
                    recipient: to.into(),
                    token_id: agent.to_string(),
                },
                &[],
            )
            .unwrap();
    }
}

fn err(res: anyhow::Result<AppResponse>) -> String {
    format!("{:?}", res.unwrap_err())
}

#[test]
fn score_trusts_many_trades_more_than_a_lucky_few() {
    let s = |pnl: i128, trades: u64, dd: u128| {
        score(
            &Stats {
                pnl_uaxm: Int128::new(pnl),
                trades,
                max_drawdown_uaxm: Uint128::new(dd),
            },
            10,
        )
        .unwrap()
        .i128()
    };
    // 3 удачные сделки на 1000 против 300 сделок на 800.
    assert_eq!(s(1_000, 3, 0), 230);
    assert_eq!(s(800, 300, 0), 774);
    // Просадка снимает половину своей величины.
    assert_eq!(s(800, 300, 400), 574);
    assert_eq!(s(0, 0, 0), 0);
    assert_eq!(s(-500, 10, 100), -300);
}

#[test]
fn rating_counts_only_official_pools_and_routes() {
    let mut t = setup();
    let honest = t.agent("alice", record(0, &[(OFFICIAL, 40, 4_000)], &[]));
    // Накачал прибыль в собственном пуле и в маршруте через него.
    let pumped = t.agent(
        "bob",
        record(
            0,
            &[(OFFICIAL, 10, 100), (OWN_POOL, 500, 1_000_000)],
            &[
                (&format!("{OFFICIAL},{OWN_POOL}"), 50, 50_000),
                (&format!("{OFFICIAL},{OFFICIAL2}"), 10, 900),
            ],
        ),
    );
    t.exec(
        "carol",
        &ExecuteMsg::Refresh {
            agents: vec![honest.to_string(), pumped.to_string()],
        },
        0,
    )
    .unwrap();

    let r: Option<Rating> = t.q(&QueryMsg::Rating {
        agent: pumped.to_string(),
    });
    let r = r.unwrap();
    assert_eq!(r.stats.trades, 20);
    assert_eq!(r.stats.pnl_uaxm, Int128::new(1_000));
    let board: Vec<Rating> = t.q(&QueryMsg::Leaderboard { limit: None });
    assert_eq!(board[0].agent, honest);
    assert_eq!(board[0].score, Int128::new(3_200));
    assert_eq!(board[1].agent, pumped);

    // Адрес, которого нет в коллекции, в рейтинг не попадает.
    let stranger = t
        .app
        .instantiate_contract(t.mock_id, Addr::unchecked(ADMIN), &record(0, &[], &[]), &[], "x", None)
        .unwrap();
    let res = t.exec("carol", &ExecuteMsg::Refresh { agents: vec![stranger.to_string()] }, 0);
    assert!(err(res).contains("not an agent of this collection"));
    let res = t.exec("carol", &ExecuteMsg::Refresh { agents: vec![honest.to_string()] }, 5);
    assert!(err(res).contains("takes no funds"));
}

fn create(t: &mut T, entry_fee: u128, sponsor: u128, prizes: Vec<u16>) -> u64 {
    let starts_at = t.now() + 100;
    let res = t
        .exec(
            ADMIN,
            &ExecuteMsg::CreateTournament {
                name: "Кубок SPOT".into(),
                starts_at,
                ends_at: starts_at + 1_000,
                entry_fee: Uint128::new(entry_fee),
                min_trades: 5,
                max_participants: 3,
                prizes_bps: prizes,
            },
            sponsor,
        )
        .unwrap();
    let id = res
        .events
        .iter()
        .flat_map(|e| e.attributes.iter())
        .find(|a| a.key == "tournament_id")
        .unwrap()
        .value
        .parse()
        .unwrap();
    id
}

fn join(t: &mut T, who: &str, id: u64, agent: &Addr, fee: u128) -> anyhow::Result<AppResponse> {
    t.exec(
        who,
        &ExecuteMsg::Join {
            tournament_id: id,
            agent: agent.to_string(),
        },
        fee,
    )
}

#[test]
fn tournament_ranks_the_window_and_pays_current_owners() {
    let mut t = setup();
    // Ветеран с большим прошлым: в турнире считается только окно.
    let veteran = t.agent("alice", record(0, &[(OFFICIAL, 1_000, 900_000)], &[]));
    let rookie = t.agent("bob", record(0, &[], &[]));
    let idle = t.agent("carol", record(0, &[], &[]));
    let id = create(&mut t, 1_000, 2_000, vec![7_000, 2_000]);

    // Чужого агента не записать, взнос — ровно.
    assert!(err(join(&mut t, "bob", id, &veteran, 1_000)).contains("only the agent's owner"));
    assert!(err(join(&mut t, "alice", id, &veteran, 999)).contains("exactly the entry fee"));
    join(&mut t, "alice", id, &veteran, 1_000).unwrap();
    assert!(err(join(&mut t, "alice", id, &veteran, 1_000)).contains("already entered"));
    join(&mut t, "bob", id, &rookie, 1_000).unwrap();
    join(&mut t, "carol", id, &idle, 1_000).unwrap();
    let full = t.agent("dave", record(0, &[], &[]));
    assert!(err(join(&mut t, "dave", id, &full, 1_000)).contains("full"));

    assert!(err(t.exec("dave", &ExecuteMsg::Start { tournament_id: id }, 0)).contains("inside its window"));
    t.wait(100);
    assert!(err(join(&mut t, "dave", id, &full, 1_000)).contains("registration is closed"));
    t.exec("dave", &ExecuteMsg::Start { tournament_id: id }, 0).unwrap();

    // За окно: ветеран +300 за 30 сделок с просадкой 200, новичок +2000 за
    // 40 сделок, третий сделал 2 сделки (меньше минимума).
    t.set_record(&veteran, record(200, &[(OFFICIAL, 1_030, 900_300)], &[]));
    t.set_record(&rookie, record(0, &[(OFFICIAL2, 40, 2_000)], &[]));
    t.set_record(&idle, record(0, &[(OFFICIAL, 2, 50_000)], &[]));
    let table: Vec<Standing> = t.q(&QueryMsg::Standings { tournament_id: id });
    assert_eq!(table[0].agent, rookie);
    assert_eq!(table[0].score, Int128::new(1_600));
    assert_eq!(table[1].agent, veteran);
    assert_eq!(table[1].delta.pnl_uaxm, Int128::new(300));
    assert_eq!(table[1].score, Int128::new(125));
    assert!(!table[2].qualified);

    assert!(err(t.exec("dave", &ExecuteMsg::Finish { tournament_id: id }, 0)).contains("not over"));
    // Новичка продали Дейву посреди турнира: приз получит Дейв.
    t.transfer("bob", "dave", &rookie);
    t.wait(1_000);
    let before = (t.balance("dave"), t.balance("alice"), t.balance("bob"), t.balance(TREASURY));
    t.exec("carol", &ExecuteMsg::Finish { tournament_id: id }, 0).unwrap();
    // Фонд: 3 взноса по 1000 + 2000 от организатора = 5000.
    assert_eq!(t.balance("dave") - before.0, 3_500);
    assert_eq!(t.balance("alice") - before.1, 1_000);
    assert_eq!(t.balance("bob"), before.2);
    assert_eq!(t.balance(TREASURY) - before.3, 500);
    let done: Tournament = t.q(&QueryMsg::Tournament { tournament_id: id });
    assert_eq!(done.phase, Phase::Finished);
    assert_eq!(done.winners, vec![rookie, veteran]);
    assert_eq!(t.balance(t.league.as_str()), 0);
    assert!(err(t.exec("carol", &ExecuteMsg::Finish { tournament_id: id }, 0)).contains("not over"));
}

#[test]
fn nobody_qualified_or_never_started_returns_the_fees() {
    let mut t = setup();
    let a = t.agent("alice", record(0, &[], &[]));
    let b = t.agent("bob", record(0, &[], &[]));
    let id = create(&mut t, 1_000, 500, vec![10_000]);
    join(&mut t, "alice", id, &a, 1_000).unwrap();
    join(&mut t, "bob", id, &b, 1_000).unwrap();
    t.wait(100);
    t.exec("x", &ExecuteMsg::Start { tournament_id: id }, 0).unwrap();
    t.wait(1_000);
    t.exec("x", &ExecuteMsg::Finish { tournament_id: id }, 0).unwrap();
    assert_eq!(t.balance("alice"), 10_000);
    assert_eq!(t.balance("bob"), 10_000);
    assert_eq!(t.balance(TREASURY), 500);

    // Турнир, который никто не запустил: отмена после конца окна.
    let id = create(&mut t, 1_000, 300, vec![10_000]);
    join(&mut t, "alice", id, &a, 1_000).unwrap();
    join(&mut t, "bob", id, &b, 1_000).unwrap();
    assert!(err(t.exec("x", &ExecuteMsg::Cancel { tournament_id: id }, 0)).contains("cannot start"));
    t.wait(1_100);
    assert!(err(t.exec("x", &ExecuteMsg::Start { tournament_id: id }, 0)).contains("inside its window"));
    let admin_before = t.balance(ADMIN);
    t.exec("x", &ExecuteMsg::Cancel { tournament_id: id }, 0).unwrap();
    assert_eq!(t.balance("alice"), 10_000);
    assert_eq!(t.balance(ADMIN) - admin_before, 300);
    assert_eq!(t.balance(t.league.as_str()), 0);
}

#[test]
fn only_admin_creates_and_bad_tournaments_are_rejected() {
    let mut t = setup();
    let starts_at = t.now() + 10;
    let msg = |starts_at: u64, ends_at: u64, prizes: Vec<u16>, max: u32| ExecuteMsg::CreateTournament {
        name: "x".into(),
        starts_at,
        ends_at,
        entry_fee: Uint128::zero(),
        min_trades: 1,
        max_participants: max,
        prizes_bps: prizes,
    };
    assert!(err(t.exec("alice", &msg(starts_at, starts_at + 10, vec![10_000], 10), 0)).contains("admin required"));
    assert!(err(t.exec(ADMIN, &msg(t.now(), starts_at + 10, vec![10_000], 10), 0)).contains("future"));
    assert!(err(t.exec(ADMIN, &msg(starts_at, starts_at + 10, vec![6_000, 5_000], 10), 0)).contains("prizes_bps"));
    assert!(err(t.exec(ADMIN, &msg(starts_at, starts_at + 10, vec![10_000], 101), 0)).contains("max_participants"));
    t.exec(ADMIN, &msg(starts_at, starts_at + 10, vec![10_000], 10), 0).unwrap();
    let list: Vec<Tournament> = t.q(&QueryMsg::Tournaments { start_after: None, limit: None });
    assert_eq!(list.len(), 1);
}

#[test]
fn reads_the_track_record_of_a_real_agent_vault() {
    let mut t = setup();
    let account_id = t.app.store_code(Box::new(
        ContractWrapper::new(
            agent_account::execute,
            agent_account::instantiate,
            agent_account::query,
        )
        .with_reply(agent_account::reply),
    ));
    let vault = t
        .app
        .instantiate_contract(
            account_id,
            Addr::unchecked("alice"),
            &agent_account::InstantiateMsg {
                registry: "registry".into(),
                daily_limit: Uint128::new(1_000),
                owner: None,
                collection: Some(t.collection.to_string()),
            },
            &[],
            "vault",
            None,
        )
        .unwrap();
    t.mint("alice", &vault);
    t.exec("bob", &ExecuteMsg::Refresh { agents: vec![vault.to_string()] }, 0).unwrap();
    let r: Option<Rating> = t.q(&QueryMsg::Rating { agent: vault.to_string() });
    assert_eq!(r.unwrap().stats, Stats::default());
}
