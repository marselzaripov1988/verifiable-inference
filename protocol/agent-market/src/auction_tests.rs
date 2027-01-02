//! Аукцион агентов и имя из доменной зоны в лоте.

use super::tests::*;
use super::*;
use cosmwasm_std::{coins, Addr, Empty};
use cw_multi_test::{AppResponse, Contract, ContractWrapper, Executor};

fn zone_code() -> Box<dyn Contract<Empty>> {
    Box::new(ContractWrapper::new(
        domain_zone::execute,
        domain_zone::instantiate,
        domain_zone::query,
    ))
}

const HOUR: u64 = 3_600;
/// Владелец зоны `agents.axm` (у нас — кошелёк, которым создаются агенты).
const ZONE_OWNER: &str = ALICE;

impl Env_ {
    fn auction(
        &mut self,
        seller: &str,
        agent: &Addr,
        start: u128,
        duration: u64,
        name: Option<&str>,
    ) -> anyhow::Result<AppResponse> {
        self.list(
            seller,
            agent,
            &NftHook::Auction {
                start_price: Uint128::new(start),
                duration,
                denom: Some(NATIVE_DENOM.into()),
                cw20: None,
                name: name.map(Into::into),
            },
        )
    }

    fn bid(&mut self, who: &str, agent: &Addr, amount: u128) -> anyhow::Result<AppResponse> {
        self.app.execute_contract(
            Addr::unchecked(who),
            self.market.clone(),
            &ExecuteMsg::Bid {
                token_id: agent.to_string(),
            },
            &coins(amount, NATIVE_DENOM),
        )
    }

    fn settle(&mut self, who: &str, agent: &Addr) -> anyhow::Result<AppResponse> {
        self.app.execute_contract(
            Addr::unchecked(who),
            self.market.clone(),
            &ExecuteMsg::Settle {
                token_id: agent.to_string(),
            },
            &[],
        )
    }

    fn lot(&self, agent: &Addr) -> Option<Auction> {
        self.app
            .wrap()
            .query_wasm_smart(
                &self.market,
                &QueryMsg::Auction {
                    token_id: agent.to_string(),
                },
            )
            .unwrap()
    }

    fn wait(&mut self, seconds: u64) {
        self.app.update_block(|b| {
            b.time = b.time.plus_seconds(seconds);
            b.height += seconds / 5;
        });
    }

    /// Зона `.axm`, имя `agents` у ZONE_OWNER, рынок знает зону.
    fn with_zone(&mut self) -> Addr {
        let id = self.app.store_code(zone_code());
        let zone = self
            .app
            .instantiate_contract(
                id,
                Addr::unchecked("admin"),
                &domain_zone::InstantiateMsg {
                    admin: None,
                    zone: "axm".into(),
                    denom: NATIVE_DENOM.into(),
                    treasury: TREASURY.into(),
                    prices: domain_zone::Prices {
                        short: Uint128::new(300),
                        four: Uint128::new(200),
                        base: Uint128::new(100),
                    },
                    grace_seconds: 30 * 86_400,
                    max_years: 10,
                },
                &[],
                "zone",
                None,
            )
            .unwrap();
        self.app
            .execute_contract(
                Addr::unchecked(ZONE_OWNER),
                zone.clone(),
                &domain_zone::ExecuteMsg::Register {
                    name: "agents".into(),
                    years: 1,
                    owner: None,
                    records: None,
                },
                &coins(100, NATIVE_DENOM),
            )
            .unwrap();
        self.app
            .execute_contract(
                Addr::unchecked("admin"),
                self.market.clone(),
                &ExecuteMsg::UpdateConfig {
                    admin: None,
                    fee_bps: None,
                    fee_collector: None,
                    cw20_tokens: None,
                    zone: Some(zone.to_string()),
                    auction: None,
                },
                &[],
            )
            .unwrap();
        zone
    }

    /// Поддомен `label.agents.axm`, владелец — сейф агента.
    fn name_agent(&mut self, zone: &Addr, label: &str, agent: &Addr) {
        self.app
            .execute_contract(
                Addr::unchecked(ZONE_OWNER),
                zone.clone(),
                &domain_zone::ExecuteMsg::SetSubdomain {
                    parent: "agents".into(),
                    label: label.into(),
                    owner: agent.to_string(),
                },
                &[],
            )
            .unwrap();
    }
}

#[test]
fn highest_bid_wins_outbid_is_refunded_and_fee_goes_to_treasury() {
    let mut env = setup();
    let agent = env.create_agent(ALICE, 1_000);
    set_runtime(&mut env, ALICE, &agent);
    env.auction(ALICE, &agent, 1_000, 24 * HOUR, None).unwrap();
    assert_eq!(env.nft_owner(&agent), env.market.to_string());
    let alice0 = env.balance(ALICE);
    let (bob0, carol0) = (env.balance(BOB), env.balance(CAROL));

    // Ниже старта, продавец сам себе, чужая монета — отказ.
    assert!(err_text(env.bid(BOB, &agent, 999)).contains("at least 1000"));
    assert!(err_text(env.bid(ALICE, &agent, 2_000)).contains("seller cannot bid"));
    let wrong_coin = env.app.execute_contract(
        Addr::unchecked(BOB),
        env.market.clone(),
        &ExecuteMsg::Bid {
            token_id: agent.to_string(),
        },
        &[],
    );
    assert!(err_text(wrong_coin).contains("exactly one coin"));

    env.bid(BOB, &agent, 1_000).unwrap();
    // Шаг 5%: после 1000 нужно не меньше 1050.
    assert!(err_text(env.bid(CAROL, &agent, 1_049)).contains("at least 1050"));
    env.bid(CAROL, &agent, 1_050).unwrap();
    // Ставка Боба вернулась сразу, деньги Кэрол лежат в рынке.
    assert_eq!(env.balance(BOB), bob0);
    assert_eq!(env.balance(CAROL), carol0 - 1_050);
    assert_eq!(env.balance(env.market.as_str()), 1_050);
    env.bid(BOB, &agent, 2_000).unwrap();
    assert_eq!(env.balance(CAROL), carol0);
    let lot = env.lot(&agent).unwrap();
    assert_eq!(lot.bids, 3);
    assert_eq!(lot.highest.as_ref().unwrap().bidder, BOB);

    // Пока торги идут, сейф заморожен, как и при продаже по цене.
    assert!(err_text(env.agent_exec(ALICE, &agent, &agent_account::ExecuteMsg::Withdraw {
        amount: Uint128::new(1)
    }))
    .contains("owner required"));
    assert!(err_text(env.settle(CAROL, &agent)).contains("still running"));
    // Продавец не снимет лот со ставками.
    let cancel = env.app.execute_contract(
        Addr::unchecked(ALICE),
        env.market.clone(),
        &ExecuteMsg::CancelAuction {
            token_id: agent.to_string(),
        },
        &[],
    );
    assert!(err_text(cancel).contains("has bids"));

    env.wait(24 * HOUR);
    assert!(err_text(env.bid(CAROL, &agent, 5_000)).contains("auction ended"));
    // Закрыть может кто угодно.
    env.settle(CAROL, &agent).unwrap();
    assert_eq!(env.nft_owner(&agent), BOB);
    assert_eq!(env.balance(ALICE), alice0 + 1_960);
    assert_eq!(env.balance(TREASURY), 40);
    assert_eq!(env.balance(env.market.as_str()), 0);
    assert!(env.lot(&agent).is_none());
    // Рабочий ключ продавца снят, сейф с монетами — у покупателя.
    let state = env.account(&agent);
    assert_eq!(state.owner, BOB);
    assert!(state.runtime.is_none());
    assert_eq!(env.balance(agent.as_str()), 1_000);
}

#[test]
fn late_bid_extends_the_auction() {
    let mut env = setup();
    let agent = env.create_agent(ALICE, 0);
    env.auction(ALICE, &agent, 100, HOUR, None).unwrap();
    let ends = env.lot(&agent).unwrap().ends_at;
    env.wait(HOUR - 60);
    env.bid(BOB, &agent, 100).unwrap();
    let now = env.app.block_info().time.seconds();
    assert_eq!(env.lot(&agent).unwrap().ends_at, now + AUCTION_EXTEND_SECONDS);
    assert!(env.lot(&agent).unwrap().ends_at > ends);
    env.wait(120);
    assert!(err_text(env.settle(BOB, &agent)).contains("still running"));
    env.bid(CAROL, &agent, 105).unwrap();
    env.wait(AUCTION_EXTEND_SECONDS);
    env.settle(BOB, &agent).unwrap();
    assert_eq!(env.nft_owner(&agent), CAROL);
}

#[test]
fn no_bids_returns_the_agent_and_seller_can_cancel_before_bids() {
    let mut env = setup();
    let agent = env.create_agent(ALICE, 0);
    assert!(err_text(env.auction(ALICE, &agent, 100, 60, None)).contains("duration"));
    assert!(err_text(env.auction(ALICE, &agent, 0, HOUR, None)).contains("start_price"));
    env.auction(ALICE, &agent, 100, HOUR, None).unwrap();
    env.wait(HOUR);
    let res = env.settle(BOB, &agent).unwrap();
    assert!(res.has_event(&cosmwasm_std::Event::new("wasm").add_attribute("result", "no_bids")));
    assert_eq!(env.nft_owner(&agent), ALICE);

    env.auction(ALICE, &agent, 100, HOUR, None).unwrap();
    let by_bob = env.app.execute_contract(
        Addr::unchecked(BOB),
        env.market.clone(),
        &ExecuteMsg::CancelAuction {
            token_id: agent.to_string(),
        },
        &[],
    );
    assert!(err_text(by_bob).contains("seller required"));
    env.app
        .execute_contract(
            Addr::unchecked(ALICE),
            env.market.clone(),
            &ExecuteMsg::CancelAuction {
                token_id: agent.to_string(),
            },
            &[],
        )
        .unwrap();
    assert_eq!(env.nft_owner(&agent), ALICE);
    let all: AuctionsResponse = env
        .app
        .wrap()
        .query_wasm_smart(&env.market, &QueryMsg::Auctions { start_after: None, limit: None })
        .unwrap();
    assert!(all.auctions.is_empty());
}

#[test]
fn auction_in_bartr() {
    let mut env = setup();
    let agent = env.create_agent(ALICE, 0);
    let bartr = env.bartr.to_string();
    env.list(
        ALICE,
        &agent,
        &NftHook::Auction {
            start_price: Uint128::new(10_000),
            duration: HOUR,
            denom: None,
            cw20: Some(bartr),
            name: None,
        },
    )
    .unwrap();
    // Монетами в аукцион за BARTR не зайти.
    assert!(err_text(env.bid(BOB, &agent, 10_000)).contains("auction currency"));
    let send = |env: &mut Env_, amount: u128| {
        env.app.execute_contract(
            Addr::unchecked(BOB),
            env.bartr.clone(),
            &cw20::Cw20ExecuteMsg::Send {
                contract: env.market.to_string(),
                amount: Uint128::new(amount),
                msg: to_json_binary(&TokenHook::Bid {
                    token_id: agent.to_string(),
                })
                .unwrap(),
            },
            &[],
        )
    };
    send(&mut env, 10_000).unwrap();
    // Перебить самого себя можно; прежняя ставка вернётся.
    send(&mut env, 20_000).unwrap();
    assert_eq!(env.bartr_balance(BOB), 30_000);
    env.wait(HOUR);
    env.settle(CAROL, &agent).unwrap();
    assert_eq!(env.bartr_balance(ALICE), 19_600);
    assert_eq!(env.bartr_balance(TREASURY), 400);
    assert_eq!(env.nft_owner(&agent), BOB);
}

#[test]
fn name_is_checked_against_the_zone_and_moves_with_the_agent() {
    let mut env = setup();
    let agent = env.create_agent(ALICE, 0);
    let other = env.create_agent(ALICE, 0);

    // Без зоны имя указать нельзя.
    assert!(err_text(env.auction(ALICE, &agent, 100, HOUR, Some("arb-2.agents.axm")))
        .contains("zone is not set"));
    let zone = env.with_zone();
    // Имени нет / оно принадлежит другому сейфу — отказ.
    assert!(err_text(env.auction(ALICE, &agent, 100, HOUR, Some("arb-2.agents.axm")))
        .contains("not active"));
    env.name_agent(&zone, "arb-2", &other);
    assert!(err_text(env.auction(ALICE, &agent, 100, HOUR, Some("arb-2.agents.axm")))
        .contains("owned by the agent"));
    env.name_agent(&zone, "arb-2", &agent);
    env.auction(ALICE, &agent, 100, HOUR, Some("arb-2")).unwrap_err();
    env.auction(ALICE, &agent, 100, HOUR, Some("arb-2.agents.axm")).unwrap();
    assert_eq!(env.lot(&agent).unwrap().name.as_deref(), Some("arb-2.agents.axm"));

    env.bid(BOB, &agent, 100).unwrap();
    env.wait(HOUR);
    env.settle(CAROL, &agent).unwrap();
    assert_eq!(env.nft_owner(&agent), BOB);
    // Имя принадлежит сейфу, а сейф теперь Боба.
    let r: Option<serde_json::Value> = env
        .app
        .wrap()
        .query_wasm_smart(&zone, &domain_zone::QueryMsg::Resolve { name: "arb-2.agents.axm".into() })
        .unwrap();
    assert_eq!(r.unwrap()["owner"], agent.to_string());
    assert_eq!(env.account(&agent).owner, BOB);
}

#[test]
fn sale_fails_safely_if_the_name_is_taken_away() {
    let mut env = setup();
    let agent = env.create_agent(ALICE, 0);
    let zone = env.with_zone();
    env.name_agent(&zone, "arb-2", &agent);
    env.auction(ALICE, &agent, 100, HOUR, Some("arb-2.agents.axm")).unwrap();
    let bob0 = env.balance(BOB);
    env.bid(BOB, &agent, 500).unwrap();
    // Владелец родителя снимает поддомен во время торгов.
    env.app
        .execute_contract(
            Addr::unchecked(ZONE_OWNER),
            zone.clone(),
            &domain_zone::ExecuteMsg::RemoveSubdomain {
                parent: "agents".into(),
                label: "arb-2".into(),
            },
            &[],
        )
        .unwrap();
    env.wait(HOUR);
    let res = env.settle(BOB, &agent).unwrap();
    assert!(res.has_event(&cosmwasm_std::Event::new("wasm").add_attribute("result", "name_lost")));
    assert_eq!(env.balance(BOB), bob0);
    assert_eq!(env.nft_owner(&agent), ALICE);

    // То же для продажи по цене: купить нельзя, пока имени нет.
    env.name_agent(&zone, "arb-2", &agent);
    env.list(
        ALICE,
        &agent,
        &NftHook::List {
            price: Uint128::new(300),
            denom: Some(NATIVE_DENOM.into()),
            cw20: None,
            name: Some("arb-2.agents.axm".into()),
        },
    )
    .unwrap();
    env.app
        .execute_contract(
            Addr::unchecked(ZONE_OWNER),
            zone,
            &domain_zone::ExecuteMsg::RemoveSubdomain {
                parent: "agents".into(),
                label: "arb-2".into(),
            },
            &[],
        )
        .unwrap();
    let buy = env.app.execute_contract(
        Addr::unchecked(BOB),
        env.market.clone(),
        &ExecuteMsg::Buy {
            token_id: agent.to_string(),
        },
        &coins(300, NATIVE_DENOM),
    );
    assert!(err_text(buy).contains("no longer owned"));
}

#[test]
fn rules_live_in_config_and_do_not_touch_running_auctions() {
    let mut env = setup();
    let first = env.create_agent(ALICE, 0);
    let second = env.create_agent(ALICE, 0);
    env.auction(ALICE, &first, 100, HOUR, None).unwrap();

    let update = |env: &mut Env_, who: &str, rules: AuctionRules| {
        env.app.execute_contract(
            Addr::unchecked(who),
            env.market.clone(),
            &ExecuteMsg::UpdateConfig {
                admin: None,
                fee_bps: None,
                fee_collector: None,
                cw20_tokens: None,
                zone: None,
                auction: Some(rules),
            },
            &[],
        )
    };
    let strict = AuctionRules {
        min_duration: 60,
        max_duration: 2 * HOUR,
        step_bps: 2_000,
        extend_seconds: 0,
    };
    assert!(err_text(update(&mut env, BOB, strict.clone())).contains("admin required"));
    let bad_step = AuctionRules { step_bps: 0, ..strict.clone() };
    assert!(err_text(update(&mut env, "admin", bad_step)).contains("step_bps"));
    let bad_span = AuctionRules { min_duration: 3 * HOUR, ..strict.clone() };
    assert!(err_text(update(&mut env, "admin", bad_span)).contains("durations"));
    update(&mut env, "admin", strict.clone()).unwrap();
    let cfg: Config = env.app.wrap().query_wasm_smart(&env.market, &QueryMsg::Config {}).unwrap();
    assert_eq!(cfg.auction, strict);

    // Новый лот — по новым условиям: срок до 2 ч, шаг 20%, без продления.
    assert!(err_text(env.auction(ALICE, &second, 100, 3 * HOUR, None)).contains("from 60 to 7200"));
    env.auction(ALICE, &second, 100, 60, None).unwrap();
    env.bid(BOB, &second, 100).unwrap();
    assert!(err_text(env.bid(CAROL, &second, 119)).contains("at least 120"));
    env.bid(CAROL, &second, 120).unwrap();
    assert_eq!(env.lot(&second).unwrap().ends_at, env.lot(&second).unwrap().started_at + 60);

    // Старый лот — по условиям при выставлении: шаг 5% и продление 10 мин.
    let lot = env.lot(&first).unwrap();
    assert_eq!((lot.step_bps, lot.extend_seconds), (500, 600));
    env.bid(BOB, &first, 100).unwrap();
    env.bid(CAROL, &first, 105).unwrap();
    env.wait(HOUR - 30);
    env.bid(BOB, &first, 111).unwrap();
    let now = env.app.block_info().time.seconds();
    assert_eq!(env.lot(&first).unwrap().ends_at, now + 600);
}
