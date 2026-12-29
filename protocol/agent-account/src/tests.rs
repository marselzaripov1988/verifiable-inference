use super::*;
use cosmwasm_std::testing::{mock_dependencies, mock_env, mock_info};
use cosmwasm_std::{from_json, ContractResult, CosmosMsg, SystemResult, Timestamp};

fn setup(deps: DepsMut) {
    instantiate(
        deps,
        mock_env(),
        mock_info("alice", &[]),
        InstantiateMsg {
            registry: "registry".into(),
            daily_limit: Uint128::new(21_000),
            owner: None,
            collection: None,
            setup: None,
        },
    )
    .unwrap();
}

fn grant(deps: DepsMut, env: &Env) {
    execute(
        deps,
        env.clone(),
        mock_info("alice", &[]),
        ExecuteMsg::SetRuntime {
            address: "worker".into(),
            expires_at: env.block.time.seconds() + 60,
        },
    )
    .unwrap();
}

fn submit() -> ExecuteMsg {
    ExecuteMsg::SubmitJob {
        prompt_hash: "0".repeat(64),
        prompt_uri: "https://example.com".into(),
        price: Uint128::new(10_000),
    }
}

fn withdraw() -> ExecuteMsg {
    ExecuteMsg::Withdraw {
        amount: Uint128::new(100),
    }
}

fn can_read(deps: Deps, env: Env, address: &str) -> bool {
    from_json(
        query(
            deps,
            env,
            QueryMsg::CanReadResult {
                address: address.into(),
            },
        )
        .unwrap(),
    )
    .unwrap()
}

#[cfg(feature = "ica")]
#[test]
fn ica_limit_survives_transfer_and_policy_changes() {
    let mut deps = mock_dependencies();
    let env = mock_env();
    setup(deps.as_mut());
    grant(deps.as_mut(), &env);

    let configure = ExecuteMsg::Ica(ica::Execute::Configure {
        connection_id: "connection-0".into(),
        remote_account: "axm1mu6edvc6zv8q9556kj7m4d75mmxl0dnv0t6qhx8386uljydtlnasstg4q7".into(),
        recipient: "axm10clqnnaplc06jv4n8a5kyx9qaatuh2au3hrasg".into(),
        daily_limit: Uint128::new(100),
    });
    let send = |amount| {
        ExecuteMsg::Ica(ica::Execute::Send {
            amount: Uint128::new(amount),
        })
    };
    let mut call =
        |sender, action| execute(deps.as_mut(), env.clone(), mock_info(sender, &[]), action);

    assert!(call("worker", configure.clone()).is_err());
    call("alice", configure.clone()).unwrap();
    call("worker", send(75)).unwrap();
    call(
        "alice",
        ExecuteMsg::TransferNft {
            recipient: "bob".into(),
            token_id: "1".into(),
        },
    )
    .unwrap();
    assert!(call("alice", send(1)).is_err());
    assert!(call("worker", send(1)).is_err());
    call("bob", configure).unwrap();
    assert!(call("bob", send(26)).is_err());
    let response = call("bob", send(25)).unwrap();
    assert!(
        matches!(&response.messages[0].msg, CosmosMsg::Stargate { type_url, .. }
        if type_url == "/ibc.applications.interchain_accounts.controller.v1.MsgSendTx")
    );

    let mut next_day = env;
    next_day.block.time = next_day.block.time.plus_seconds(DAY);
    execute(deps.as_mut(), next_day, mock_info("bob", &[]), send(100)).unwrap();
}

#[test]
fn transfer_revokes_while_the_account_and_its_budget_stay_put() {
    let mut deps = mock_dependencies();
    let env = mock_env();
    setup(deps.as_mut());
    grant(deps.as_mut(), &env);
    assert!(can_read(deps.as_ref(), env.clone(), "worker"));
    assert!(execute(
        deps.as_mut(),
        env.clone(),
        mock_info("worker", &[]),
        withdraw()
    )
    .is_err());
    execute(
        deps.as_mut(),
        env.clone(),
        mock_info("alice", &[]),
        ExecuteMsg::TransferNft {
            recipient: "bob".into(),
            token_id: TOKEN_ID.into(),
        },
    )
    .unwrap();
    for old in ["alice", "worker"] {
        assert!(!can_read(deps.as_ref(), env.clone(), old));
        assert!(execute(deps.as_mut(), env.clone(), mock_info(old, &[]), submit()).is_err());
        assert!(execute(deps.as_mut(), env.clone(), mock_info(old, &[]), withdraw()).is_err());
    }
    assert!(can_read(deps.as_ref(), env.clone(), "bob"));
    let result = execute(
        deps.as_mut(),
        env.clone(),
        mock_info("bob", &[]),
        withdraw(),
    )
    .unwrap();
    assert_eq!(
        result.messages[0].msg,
        CosmosMsg::Bank(BankMsg::Send {
            to_address: "bob".into(),
            amount: vec![coin(100, DENOM)],
        })
    );
    execute(
        deps.as_mut(),
        env.clone(),
        mock_info("bob", &[]),
        ExecuteMsg::TransferNft {
            recipient: "alice".into(),
            token_id: TOKEN_ID.into(),
        },
    )
    .unwrap();
    assert!(!can_read(deps.as_ref(), env, "worker"));
    let state = STATE.load(deps.as_ref().storage).unwrap();
    assert_eq!(state.ownership_epoch, 2);
    assert_eq!(state.registry, Addr::unchecked("registry"));
    assert_eq!(state.daily_limit, Uint128::new(21_000));
}

#[test]
fn runtime_pays_the_registry_with_fee_and_respects_the_daily_cap() {
    let mut deps = mock_dependencies();
    let env = mock_env();
    setup(deps.as_mut());
    grant(deps.as_mut(), &env);
    deps.querier.update_wasm(|_| {
        SystemResult::Ok(ContractResult::Ok(Binary::from(
            br#"{"settlement":{"native":"uaxm"},"verifier_fee_bps":485,"other_field":true}"#
                .as_slice(),
        )))
    });
    let worker = mock_info("worker", &[]);
    for _ in 0..2 {
        let res = execute(deps.as_mut(), env.clone(), worker.clone(), submit()).unwrap();
        let CosmosMsg::Wasm(WasmMsg::Execute {
            contract_addr,
            funds,
            ..
        }) = &res.messages[0].msg
        else {
            panic!("expected call to registry");
        };
        assert_eq!(contract_addr, "registry");
        assert_eq!(funds, &[coin(10_485, DENOM)]);
    }
    assert_eq!(
        execute(deps.as_mut(), env.clone(), worker.clone(), submit()),
        Err(bad("daily limit exceeded")),
    );
    let mut tomorrow = env;
    tomorrow.block.time = Timestamp::from_seconds(tomorrow.block.time.seconds() + DAY);
    assert_eq!(
        execute(deps.as_mut(), tomorrow.clone(), worker, submit()),
        Err(bad("active runtime or owner required")),
    );
    execute(deps.as_mut(), tomorrow, mock_info("alice", &[]), submit()).unwrap();
    assert_eq!(
        STATE.load(deps.as_ref().storage).unwrap().spent,
        Uint128::new(10_485)
    );
}

#[test]
fn cw20_registry_is_paid_with_send_and_hook() {
    let mut deps = mock_dependencies();
    let env = mock_env();
    setup(deps.as_mut());
    grant(deps.as_mut(), &env);
    deps.querier.update_wasm(|_| {
        SystemResult::Ok(ContractResult::Ok(Binary::from(
            br#"{"settlement":{"cw20":"bartr"},"verifier_fee_bps":485}"#.as_slice(),
        )))
    });
    let res = execute(deps.as_mut(), env.clone(), mock_info("worker", &[]), submit()).unwrap();
    let CosmosMsg::Wasm(WasmMsg::Execute {
        contract_addr,
        msg,
        funds,
    }) = &res.messages[0].msg
    else {
        panic!("expected call to token");
    };
    assert_eq!(contract_addr, "bartr");
    assert!(funds.is_empty());
    let send: serde_json::Value = from_json(msg).unwrap();
    assert_eq!(send["send"]["contract"], "registry");
    assert_eq!(send["send"]["amount"], "10485");
    let hook = Binary::from_base64(send["send"]["msg"].as_str().unwrap()).unwrap();
    let hook: serde_json::Value = from_json(hook).unwrap();
    assert_eq!(hook["submit_job"]["price"], "10000");
    assert_eq!(hook["submit_job"]["prompt_uri"], "https://example.com");
    // Тот же дневной предел, только в единицах токена.
    execute(deps.as_mut(), env.clone(), mock_info("worker", &[]), submit()).unwrap();
    assert_eq!(
        execute(deps.as_mut(), env, mock_info("worker", &[]), submit()),
        Err(bad("daily limit exceeded")),
    );
}

#[test]
fn foreign_native_denom_is_refused() {
    let mut deps = mock_dependencies();
    setup(deps.as_mut());
    deps.querier.update_wasm(|_| {
        SystemResult::Ok(ContractResult::Ok(Binary::from(
            br#"{"settlement":{"native":"uother"},"verifier_fee_bps":485}"#.as_slice(),
        )))
    });
    assert_eq!(
        execute(deps.as_mut(), mock_env(), mock_info("alice", &[]), submit()),
        Err(bad("registry must settle in uaxm or CW20")),
    );
}

#[test]
fn creator_can_name_another_owner() {
    let mut deps = mock_dependencies();
    instantiate(
        deps.as_mut(),
        mock_env(),
        mock_info("factory", &[]),
        InstantiateMsg {
            registry: "registry".into(),
            daily_limit: Uint128::new(1),
            owner: Some("alice".into()),
            collection: None,
            setup: None,
        },
    )
    .unwrap();
    assert_eq!(STATE.load(deps.as_ref().storage).unwrap().owner, "alice");
    assert_eq!(
        execute(deps.as_mut(), mock_env(), mock_info("factory", &[]), withdraw()),
        Err(bad("owner required")),
    );
    // Старое сообщение без поля owner по-прежнему принимается.
    let legacy: InstantiateMsg =
        from_json(br#"{"registry":"registry","daily_limit":"1"}"#.as_slice()).unwrap();
    assert!(legacy.owner.is_none());
}

#[test]
fn migrate_keeps_state() {
    let mut deps = mock_dependencies();
    setup(deps.as_mut());
    let res = migrate(deps.as_mut(), mock_env(), cosmwasm_std::Empty {}).unwrap();
    assert_eq!(res.attributes[1].value, "alice");
}

mod spot {
    use super::*;
    use crate::trade::{AssetInput, Execute as Trade, Side};

    fn call(deps: DepsMut, env: &Env, sender: &str, action: Trade) -> StdResult<Response> {
        execute(deps, env.clone(), mock_info(sender, &[]), ExecuteMsg::Trade(action))
    }

    fn body(msg: &CosmosMsg) -> (String, String, Vec<cosmwasm_std::Coin>) {
        match msg {
            CosmosMsg::Wasm(WasmMsg::Execute {
                contract_addr,
                msg,
                funds,
            }) => (
                contract_addr.clone(),
                String::from_utf8(msg.to_vec()).unwrap(),
                funds.clone(),
            ),
            other => panic!("unexpected message {other:?}"),
        }
    }

    /// Пара AXM/AUSD как в ответе SPOT: Token1 = AXM, Token2 = AUSD (CW20).
    fn configure(deps: &mut cosmwasm_std::OwnedDeps<cosmwasm_std::MemoryStorage, cosmwasm_std::testing::MockApi, cosmwasm_std::testing::MockQuerier>, env: &Env) {
        setup(deps.as_mut());
        grant(deps.as_mut(), env);
        // Сейф снимает балансы пары до и после сделки (послужной список).
        deps.querier.update_wasm(|_| {
            cosmwasm_std::SystemResult::Ok(cosmwasm_std::ContractResult::Ok(
                to_json_binary(&serde_json::json!({"balance": "0"})).unwrap(),
            ))
        });
        call(
            deps.as_mut(),
            env,
            "alice",
            Trade::SetPair {
                pool: "pool".into(),
                orders: "orders".into(),
                token1: AssetInput::Native("uaxm".into()),
                token2: AssetInput::Cw20("ausd".into()),
            },
        )
        .unwrap();
        for asset in [AssetInput::Native("uaxm".into()), AssetInput::Cw20("ausd".into())] {
            call(
                deps.as_mut(),
                env,
                "alice",
                Trade::SetLimit {
                    asset,
                    per_trade: Uint128::new(1_000_000),
                    daily: Uint128::new(1_500_000),
                },
            )
            .unwrap();
        }
    }

    /// Ответ на торговое сообщение, как его вызвал бы узел.
    fn settle(deps: DepsMut, env: &Env) {
        crate::reply(
            deps,
            env.clone(),
            cosmwasm_std::Reply {
                id: crate::record::TRADE_REPLY,
                result: cosmwasm_std::SubMsgResult::Ok(cosmwasm_std::SubMsgResponse {
                    events: vec![],
                    data: None,
                }),
            },
        )
        .unwrap();
    }

        fn swap(input: Side, amount: u128, min_output: u128) -> Trade {
        Trade::Swap {
            pool: "pool".into(),
            input,
            amount: Uint128::new(amount),
            min_output: Uint128::new(min_output),
        }
    }

    #[test]
    fn only_owner_sets_policy() {
        let mut deps = mock_dependencies();
        let env = mock_env();
        configure(&mut deps, &env);
        for sender in ["worker", "mallory"] {
            assert!(call(
                deps.as_mut(),
                &env,
                sender,
                Trade::SetLimit {
                    asset: AssetInput::Native("uaxm".into()),
                    per_trade: Uint128::new(u128::MAX),
                    daily: Uint128::new(u128::MAX),
                },
            )
            .is_err());
            assert!(call(deps.as_mut(), &env, sender, Trade::RemovePair { pool: "pool".into() }).is_err());
        }
    }

    #[test]
    fn native_swap_matches_spot_abi() {
        let mut deps = mock_dependencies();
        let env = mock_env();
        configure(&mut deps, &env);
        let res = call(deps.as_mut(), &env, "worker", swap(Side::Token1, 1_000_000, 500)).unwrap();
        assert_eq!(res.messages.len(), 1);
        let (to, msg, funds) = body(&res.messages[0].msg);
        assert_eq!(to, "pool");
        assert_eq!(
            msg,
            r#"{"swap":{"input_token":"Token1","input_amount":"1000000","min_output":"500"}}"#
        );
        assert_eq!(funds, vec![coin(1_000_000, "uaxm")]);
    }

    #[test]
    fn cw20_swap_grants_exact_allowance_in_same_tx() {
        let mut deps = mock_dependencies();
        let env = mock_env();
        configure(&mut deps, &env);
        let res = call(deps.as_mut(), &env, "worker", swap(Side::Token2, 1_000, 1_000_000)).unwrap();
        assert_eq!(res.messages.len(), 2);
        let (to, msg, funds) = body(&res.messages[0].msg);
        assert_eq!(to, "ausd");
        assert_eq!(
            msg,
            r#"{"increase_allowance":{"spender":"pool","amount":"1000","expires":null}}"#
        );
        assert!(funds.is_empty());
        let (to, msg, funds) = body(&res.messages[1].msg);
        assert_eq!(to, "pool");
        assert_eq!(
            msg,
            r#"{"swap":{"input_token":"Token2","input_amount":"1000","min_output":"1000000"}}"#
        );
        assert!(funds.is_empty());
    }

    #[test]
    fn swap_guards() {
        let mut deps = mock_dependencies();
        let mut env = mock_env();
        configure(&mut deps, &env);
        // без защиты от проскальзывания
        assert!(call(deps.as_mut(), &env, "worker", swap(Side::Token1, 1_000, 0)).is_err());
        // пул вне списка
        let other = Trade::Swap {
            pool: "evilpool".into(),
            input: Side::Token1,
            amount: Uint128::new(1),
            min_output: Uint128::new(1),
        };
        assert!(call(deps.as_mut(), &env, "worker", other).is_err());
        // предел на сделку
        assert!(call(deps.as_mut(), &env, "worker", swap(Side::Token1, 1_000_001, 1)).is_err());
        // суточный предел: 1 000 000 + 500 000 можно, ещё 1 нельзя
        call(deps.as_mut(), &env, "worker", swap(Side::Token1, 1_000_000, 1)).unwrap();
        call(deps.as_mut(), &env, "worker", swap(Side::Token1, 500_000, 1)).unwrap();
        assert!(call(deps.as_mut(), &env, "worker", swap(Side::Token1, 1, 1)).is_err());
        // другой актив считается отдельно
        call(deps.as_mut(), &env, "worker", swap(Side::Token2, 1_000, 1)).unwrap();
        // на следующий день UTC предел снова полный
        env.block.time = env.block.time.plus_seconds(DAY);
        grant(deps.as_mut(), &env);
        call(deps.as_mut(), &env, "worker", swap(Side::Token1, 1_000_000, 1)).unwrap();
        // нулевой суточный предел останавливает актив
        call(
            deps.as_mut(),
            &env,
            "alice",
            Trade::SetLimit {
                asset: AssetInput::Native("uaxm".into()),
                per_trade: Uint128::new(1_000_000),
                daily: Uint128::zero(),
            },
        )
        .unwrap();
        assert!(call(deps.as_mut(), &env, "worker", swap(Side::Token1, 1, 1)).is_err());
    }

    #[test]
    fn asset_without_limit_cannot_be_traded() {
        let mut deps = mock_dependencies();
        let env = mock_env();
        setup(deps.as_mut());
        call(
            deps.as_mut(),
            &env,
            "alice",
            Trade::SetPair {
                pool: "pool".into(),
                orders: "orders".into(),
                token1: AssetInput::Native("uaxm".into()),
                token2: AssetInput::Cw20("ausd".into()),
            },
        )
        .unwrap();
        assert!(call(deps.as_mut(), &env, "alice", swap(Side::Token1, 1, 1)).is_err());
    }

    #[test]
    fn orders_match_spot_abi() {
        let mut deps = mock_dependencies();
        let env = mock_env();
        configure(&mut deps, &env);
        let place = Trade::PlaceOrder {
            pool: "pool".into(),
            input: Side::Token1,
            amount: Uint128::new(1_000_000),
            min_output: Uint128::new(500),
            expires: 0,
        };
        let res = call(deps.as_mut(), &env, "worker", place.clone()).unwrap();
        assert_eq!(res.messages[0].id, crate::record::TRADE_REPLY);
        settle(deps.as_mut(), &env);
        // Одна открытая заявка на пул.
        assert!(call(deps.as_mut(), &env, "worker", place.clone()).is_err());
        let (to, msg, funds) = body(&res.messages[0].msg);
        assert_eq!(to, "orders");
        assert_eq!(
            msg,
            r#"{"place_native":{"input":"token1","amount":"1000000","min_output":"500","expires":0,"cycle_return":null,"execution_fee":null}}"#
        );
        assert_eq!(funds, vec![coin(1_000_000, "uaxm")]);

        let res = call(deps.as_mut(), &env, "worker", Trade::ExecuteOrder { pool: "pool".into(), id: 123 }).unwrap();
        assert_eq!(body(&res.messages[0].msg), ("orders".into(), r#"{"execute":{"id":123}}"#.into(), vec![]));
        settle(deps.as_mut(), &env);
        let again = Trade::PlaceOrder {
            pool: "pool".into(),
            input: Side::Token1,
            amount: Uint128::new(400_000),
            min_output: Uint128::new(200),
            expires: 0,
        };
        call(deps.as_mut(), &env, "worker", again).unwrap();
        settle(deps.as_mut(), &env);
        let res = call(deps.as_mut(), &env, "worker", Trade::CancelOrder { pool: "pool".into(), id: 123 }).unwrap();
        assert_eq!(body(&res.messages[0].msg), ("orders".into(), r#"{"cancel":{"id":123}}"#.into(), vec![]));

        // заявка с CW20 на входе пока не поддержана
        let cw20 = Trade::PlaceOrder {
            pool: "pool".into(),
            input: Side::Token2,
            amount: Uint128::new(1_000),
            min_output: Uint128::new(1),
            expires: 0,
        };
        assert!(call(deps.as_mut(), &env, "worker", cw20).is_err());
    }

    #[test]
    fn expired_or_transferred_runtime_cannot_trade() {
        let mut deps = mock_dependencies();
        let mut env = mock_env();
        configure(&mut deps, &env);
        assert!(call(deps.as_mut(), &env, "mallory", swap(Side::Token1, 1, 1)).is_err());
        env.block.time = env.block.time.plus_seconds(61);
        assert!(call(deps.as_mut(), &env, "worker", swap(Side::Token1, 1, 1)).is_err());
        grant(deps.as_mut(), &env);
        execute(
            deps.as_mut(),
            env.clone(),
            mock_info("alice", &[]),
            ExecuteMsg::TransferNft {
                recipient: "bob".into(),
                token_id: "1".into(),
            },
        )
        .unwrap();
        assert!(call(deps.as_mut(), &env, "worker", swap(Side::Token1, 1, 1)).is_err());
        assert!(call(deps.as_mut(), &env, "alice", swap(Side::Token1, 1, 1)).is_err());
        call(deps.as_mut(), &env, "bob", swap(Side::Token1, 1, 1)).unwrap();
    }

    #[test]
    fn only_owner_withdraws_cw20() {
        let mut deps = mock_dependencies();
        let env = mock_env();
        configure(&mut deps, &env);
        let withdraw = || ExecuteMsg::WithdrawCw20 {
            token: "ausd".into(),
            amount: Uint128::new(5),
        };
        assert!(execute(deps.as_mut(), env.clone(), mock_info("worker", &[]), withdraw()).is_err());
        let res = execute(deps.as_mut(), env.clone(), mock_info("alice", &[]), withdraw()).unwrap();
        assert_eq!(
            body(&res.messages[0].msg),
            ("ausd".into(), r#"{"transfer":{"recipient":"alice","amount":"5"}}"#.into(), vec![])
        );
    }

    mod route {
        use super::*;
        use crate::trade::Hop;
        use cosmwasm_std::{testing::MOCK_CONTRACT_ADDR, WasmQuery};
        use std::collections::HashMap;

        type Deps_ = cosmwasm_std::OwnedDeps<
            cosmwasm_std::MemoryStorage,
            cosmwasm_std::testing::MockApi,
            cosmwasm_std::testing::MockQuerier,
        >;

        /// Балансы сейфа: AXM в банке, CW20 — ответом токена на `balance`.
        fn hold(deps: &mut Deps_, axm: u128, cw20: &[(&str, u128)]) {
            deps.querier
                .update_balance(MOCK_CONTRACT_ADDR, vec![cosmwasm_std::coin(axm, "uaxm")]);
            let map: HashMap<String, u128> =
                cw20.iter().map(|(k, v)| (k.to_string(), *v)).collect();
            deps.querier.update_wasm(move |q| match q {
                WasmQuery::Smart { contract_addr, .. } => SystemResult::Ok(ContractResult::Ok(
                    to_json_binary(&serde_json::json!({
                        "balance": map.get(contract_addr).copied().unwrap_or(0).to_string()
                    }))
                    .unwrap(),
                )),
                // Пул вне белого списка: код не из разрешённых.
                WasmQuery::ContractInfo { .. } => SystemResult::Ok(ContractResult::Ok(
                    to_json_binary(&serde_json::json!({
                        "code_id": 9, "creator": "x", "admin": null, "pinned": false, "ibc_port": null
                    }))
                    .unwrap(),
                )),
                _ => panic!("unexpected query"),
            });
        }

        /// Круг AXM → A → B → AXM: пулы AXM/A, A/B, AXM/B.
        fn configure3(deps: &mut Deps_, env: &Env) {
            setup(deps.as_mut());
            grant(deps.as_mut(), env);
            for (pool, t1, t2) in [
                ("pool_a", AssetInput::Native("uaxm".into()), AssetInput::Cw20("tok_a".into())),
                ("pool_ab", AssetInput::Cw20("tok_a".into()), AssetInput::Cw20("tok_b".into())),
                ("pool_b", AssetInput::Native("uaxm".into()), AssetInput::Cw20("tok_b".into())),
            ] {
                call(
                    deps.as_mut(),
                    env,
                    "alice",
                    Trade::SetPair {
                        pool: pool.into(),
                        orders: "orders".into(),
                        token1: t1,
                        token2: t2,
                    },
                )
                .unwrap();
            }
            call(
                deps.as_mut(),
                env,
                "alice",
                Trade::SetLimit {
                    asset: AssetInput::Native("uaxm".into()),
                    per_trade: Uint128::new(1_000_000),
                    daily: Uint128::new(1_500_000),
                },
            )
            .unwrap();
        }

        fn hops3() -> Vec<Hop> {
            vec![
                Hop { pool: "pool_a".into(), input: Side::Token1 },
                Hop { pool: "pool_ab".into(), input: Side::Token1 },
                Hop { pool: "pool_b".into(), input: Side::Token2 },
            ]
        }

        fn route(hops: Vec<Hop>, amount: u128, min_return: u128) -> Trade {
            Trade::Route {
                hops,
                amount: Uint128::new(amount),
                min_return: Uint128::new(min_return),
            }
        }

        /// Ответ цепочки на своп шага: пул `pool` отдал `out`.
        fn hop_done(deps: DepsMut, env: &Env, pool: &str, out: u128) -> StdResult<Response> {
            use cosmwasm_std::{Event, Reply, SubMsgResponse, SubMsgResult};
            crate::reply(
                deps,
                env.clone(),
                Reply {
                    id: crate::trade::ROUTE_REPLY,
                    result: SubMsgResult::Ok(SubMsgResponse {
                        events: vec![
                            // Событие токена с тем же ключом — не в счёт.
                            Event::new("wasm")
                                .add_attribute("_contract_address", "tok_a")
                                .add_attribute("token_bought", "999999"),
                            Event::new("wasm")
                                .add_attribute("_contract_address", pool)
                                .add_attribute("native_sold", "1")
                                .add_attribute("token_bought", out.to_string()),
                        ],
                        data: None,
                    }),
                },
            )
        }

        #[test]
        fn three_hop_cycle_runs_atomically() {
            let mut deps = mock_dependencies();
            let env = mock_env();
            configure3(&mut deps, &env);
            // До маршрута: 5 AXM, 7 A и 0 B уже лежат в сейфе.
            hold(&mut deps, 5_000_000, &[("tok_a", 7), ("tok_b", 0)]);
            let res = call(deps.as_mut(), &env, "worker", route(hops3(), 1_000_000, 1_010_000)).unwrap();
            // Один своп с ответом; следующие шаги — по ответам.
            assert_eq!(res.messages.len(), 1);
            assert_eq!(res.messages[0].id, crate::trade::ROUTE_REPLY);
            assert_eq!(
                body(&res.messages[0].msg),
                (
                    "pool_a".into(),
                    r#"{"swap":{"input_token":"Token1","input_amount":"1000000","min_output":"1"}}"#.into(),
                    vec![cosmwasm_std::coin(1_000_000, "uaxm")]
                )
            );
            // Шаг 0 исполнен: пул AXM/A отдал 500 A.
            let res = hop_done(deps.as_mut(), &env, "pool_a", 500).unwrap();
            assert_eq!(res.messages.len(), 2);
            assert_eq!(
                body(&res.messages[0].msg),
                ("tok_a".into(), r#"{"increase_allowance":{"spender":"pool_ab","amount":"500","expires":null}}"#.into(), vec![])
            );
            assert_eq!(res.messages[1].id, crate::trade::ROUTE_REPLY);
            assert_eq!(
                body(&res.messages[1].msg).1,
                r#"{"swap":{"input_token":"Token1","input_amount":"500","min_output":"1"}}"#
            );
            // Ответ не от того пула — откат.
            assert!(hop_done(deps.as_mut(), &env, "pool_a", 300).is_err());
            // Шаг 1: пул A/B отдал 300 B; в пул AXM/B B входит как Token2.
            let res = hop_done(deps.as_mut(), &env, "pool_ab", 300).unwrap();
            assert_eq!(
                body(&res.messages[1].msg),
                (
                    "pool_b".into(),
                    r#"{"swap":{"input_token":"Token2","input_amount":"300","min_output":"1"}}"#.into(),
                    vec![]
                )
            );
            // Вернулось 1 009 999 — на единицу меньше min_return: откат.
            hold(&mut deps, 5_009_999, &[]);
            assert!(hop_done(deps.as_mut(), &env, "pool_b", 1_009_999).is_err());
            hold(&mut deps, 5_010_000, &[]);
            hop_done(deps.as_mut(), &env, "pool_b", 1_010_000).unwrap();
            // Маршрут закрыт: ещё один ответ без маршрута — ошибка.
            assert!(hop_done(deps.as_mut(), &env, "pool_b", 1).is_err());
        }

        #[test]
        fn hop_with_no_output_rolls_back() {
            let mut deps = mock_dependencies();
            let env = mock_env();
            configure3(&mut deps, &env);
            hold(&mut deps, 5_000_000, &[]);
            call(deps.as_mut(), &env, "worker", route(hops3(), 1_000, 2_000)).unwrap();
            assert!(hop_done(deps.as_mut(), &env, "pool_a", 0).is_err());
            assert!(hop_done(deps.as_mut(), &env, "elsewhere", 5).is_err());
        }

        #[test]
        fn route_rules() {
            let mut deps = mock_dependencies();
            let env = mock_env();
            configure3(&mut deps, &env);
            hold(&mut deps, 5_000_000, &[]);
            let worker = |deps: &mut Deps_, t| call(deps.as_mut(), &env, "worker", t);
            // Без прибыли маршрут не принимается.
            assert!(worker(&mut deps, route(hops3(), 1_000_000, 1_000_000)).is_err());
            // Не круг: кончается в B.
            assert!(worker(&mut deps, route(hops3()[..2].to_vec(), 1_000, 2_000)).is_err());
            // Шаги не стыкуются: из AXM/A в A/B со стороны B.
            let mut broken = hops3();
            broken[1].input = Side::Token2;
            assert!(worker(&mut deps, route(broken, 1_000, 2_000)).is_err());
            // Пул не в белом списке.
            let mut foreign = hops3();
            foreign[1].pool = "elsewhere".into();
            assert!(worker(&mut deps, route(foreign, 1_000, 2_000)).is_err());
            // Один шаг и пять шагов — нельзя.
            assert!(worker(&mut deps, route(hops3()[..1].to_vec(), 1_000, 2_000)).is_err());
            let mut five = hops3();
            five.extend(hops3()[..2].to_vec());
            assert!(worker(&mut deps, route(five, 1_000, 2_000)).is_err());
            // Предел на сделку по стартовому активу.
            assert!(worker(&mut deps, route(hops3(), 1_000_001, 2_000_000)).is_err());
            // Посторонний не ведёт маршрут.
            assert!(call(deps.as_mut(), &env, "mallory", route(hops3(), 1_000, 2_000)).is_err());
            // Верный круг на весь предел проходит.
            worker(&mut deps, route(hops3(), 1_000_000, 1_000_001)).unwrap();
        }

        #[test]
        fn route_counts_against_daily_limit() {
            let mut deps = mock_dependencies();
            let env = mock_env();
            configure3(&mut deps, &env);
            hold(&mut deps, 5_000_000, &[]);
            call(deps.as_mut(), &env, "worker", route(hops3(), 1_000_000, 1_000_001)).unwrap();
            hop_done(deps.as_mut(), &env, "pool_a", 5).unwrap();
            hop_done(deps.as_mut(), &env, "pool_ab", 5).unwrap();
            hold(&mut deps, 5_000_001, &[]);
            hop_done(deps.as_mut(), &env, "pool_b", 1_000_001).unwrap();
            // Суточный предел: 1 000 000 + 600 000 > 1 500 000.
            let again = route(hops3(), 600_000, 600_001);
            assert!(call(deps.as_mut(), &env, "worker", again).is_err());
        }

        #[test]
        fn two_pools_of_one_pair_and_four_hops() {
            let mut deps = mock_dependencies();
            let env = mock_env();
            configure3(&mut deps, &env);
            for (pool, t1, t2) in [
                ("pool_a2", AssetInput::Native("uaxm".into()), AssetInput::Cw20("tok_a".into())),
                ("pool_bc", AssetInput::Cw20("tok_b".into()), AssetInput::Cw20("tok_c".into())),
                ("pool_c", AssetInput::Native("uaxm".into()), AssetInput::Cw20("tok_c".into())),
            ] {
                call(
                    deps.as_mut(),
                    &env,
                    "alice",
                    Trade::SetPair { pool: pool.into(), orders: "orders".into(), token1: t1, token2: t2 },
                )
                .unwrap();
            }
            hold(&mut deps, 5_000_000, &[]);
            // AXM → A в одном пуле, A → AXM в другом.
            let two = vec![
                Hop { pool: "pool_a".into(), input: Side::Token1 },
                Hop { pool: "pool_a2".into(), input: Side::Token2 },
            ];
            let res = call(deps.as_mut(), &env, "worker", route(two, 1_000, 1_001)).unwrap();
            assert_eq!(res.messages.len(), 1);
            // Незакрытый маршрут не даёт начать новый (в цепочке он откатится).
            let four = vec![
                Hop { pool: "pool_a".into(), input: Side::Token1 },
                Hop { pool: "pool_ab".into(), input: Side::Token1 },
                Hop { pool: "pool_bc".into(), input: Side::Token1 },
                Hop { pool: "pool_c".into(), input: Side::Token2 },
            ];
            assert!(call(deps.as_mut(), &env, "worker", route(four.clone(), 1_000, 1_001)).is_err());
            let mut deps = mock_dependencies();
            configure3(&mut deps, &env);
            for (pool, t1, t2) in [
                ("pool_bc", AssetInput::Cw20("tok_b".into()), AssetInput::Cw20("tok_c".into())),
                ("pool_c", AssetInput::Native("uaxm".into()), AssetInput::Cw20("tok_c".into())),
            ] {
                call(
                    deps.as_mut(),
                    &env,
                    "alice",
                    Trade::SetPair { pool: pool.into(), orders: "orders".into(), token1: t1, token2: t2 },
                )
                .unwrap();
            }
            hold(&mut deps, 5_000_000, &[]);
            let res = call(deps.as_mut(), &env, "worker", route(four, 1_000, 1_001)).unwrap();
            assert_eq!(res.messages.len(), 1);
            // Круг, где актив встречается дважды, не принимается.
            let mut deps = mock_dependencies();
            configure3(&mut deps, &env);
            hold(&mut deps, 5_000_000, &[]);
            let twice = vec![
                Hop { pool: "pool_a".into(), input: Side::Token1 },
                Hop { pool: "pool_ab".into(), input: Side::Token1 },
                Hop { pool: "pool_ab".into(), input: Side::Token2 },
                Hop { pool: "pool_a".into(), input: Side::Token2 },
            ];
            assert!(call(deps.as_mut(), &env, "worker", route(twice, 1_000, 1_001)).is_err());
        }

        /// Пулы вне белого списка: код контракта и токены отвечает «цепочка».
        fn chain(deps: &mut Deps_, axm: u128) {
            deps.querier
                .update_balance(MOCK_CONTRACT_ADDR, vec![cosmwasm_std::coin(axm, "uaxm")]);
            deps.querier.update_wasm(|q| {
                let ok = |v: serde_json::Value| {
                    SystemResult::Ok(ContractResult::Ok(to_json_binary(&v).unwrap()))
                };
                let denom = |t: &str| {
                    if t == "uaxm" {
                        serde_json::json!({"native": "uaxm"})
                    } else {
                        serde_json::json!({"cw20": t})
                    }
                };
                match q {
                    WasmQuery::ContractInfo { contract_addr } => {
                        let code = if contract_addr.starts_with("spot_") { 2 } else { 9 };
                        ok(serde_json::json!({"code_id": code, "creator": "spot", "admin": null, "pinned": false, "ibc_port": null}))
                    }
                    WasmQuery::Smart { contract_addr, msg } => {
                        let msg = String::from_utf8(msg.to_vec()).unwrap();
                        if msg.contains("balance") {
                            return ok(serde_json::json!({"balance": "0"}));
                        }
                        let (t1, t2) = match contract_addr.trim_start_matches("spot_").trim_start_matches("fake_") {
                            "x" => ("uaxm", "tok_x"),
                            "xy" => ("tok_x", "tok_y"),
                            "y" => ("uaxm", "tok_y"),
                            other => panic!("unknown pool {other}"),
                        };
                        ok(serde_json::json!({
                            "token1_denom": denom(t1), "token1_reserve": "1",
                            "token2_denom": denom(t2), "token2_reserve": "1",
                            "lp_token": "lp"
                        }))
                    }
                    _ => panic!("unexpected query"),
                }
            });
        }

        #[test]
        fn route_through_any_spot_pool() {
            let mut deps = mock_dependencies();
            let env = mock_env();
            setup(deps.as_mut());
            grant(deps.as_mut(), &env);
            call(
                deps.as_mut(),
                &env,
                "alice",
                Trade::SetLimit {
                    asset: AssetInput::Native("uaxm".into()),
                    per_trade: Uint128::new(1_000_000),
                    daily: Uint128::new(1_500_000),
                },
            )
            .unwrap();
            chain(&mut deps, 5_000_000);
            let hops = |p: &str| {
                vec![
                    Hop { pool: format!("{p}x"), input: Side::Token1 },
                    Hop { pool: format!("{p}xy"), input: Side::Token1 },
                    Hop { pool: format!("{p}y"), input: Side::Token2 },
                ]
            };
            // Коды не разрешены — пулы вне белого списка не годятся.
            assert!(call(deps.as_mut(), &env, "worker", route(hops("spot_"), 1_000, 2_000)).is_err());
            // Рабочий ключ не может разрешить коды.
            assert!(call(deps.as_mut(), &env, "worker", Trade::SetRouteCodes { codes: vec![2] }).is_err());
            call(deps.as_mut(), &env, "alice", Trade::SetRouteCodes { codes: vec![2, 2] }).unwrap();
            // Пул чужого кода (9) — нет, даже с теми же токенами.
            assert!(call(deps.as_mut(), &env, "worker", route(hops("fake_"), 1_000, 2_000)).is_err());
            let res = call(deps.as_mut(), &env, "worker", route(hops("spot_"), 1_000, 2_000)).unwrap();
            assert_eq!(res.messages.len(), 1);
            assert_eq!(body(&res.messages[0].msg).0, "spot_x");
            // Довести круг: токены пулов теперь запомнены.
            hop_done(deps.as_mut(), &env, "spot_x", 10).unwrap();
            hop_done(deps.as_mut(), &env, "spot_xy", 10).unwrap();
            deps.querier
                .update_balance(MOCK_CONTRACT_ADDR, vec![cosmwasm_std::coin(5_001_000, "uaxm")]);
            hop_done(deps.as_mut(), &env, "spot_y", 2_000).unwrap();
            // Запомненный пул без разрешённого кода — снова нельзя.
            call(deps.as_mut(), &env, "alice", Trade::SetRouteCodes { codes: vec![] }).unwrap();
            assert!(call(deps.as_mut(), &env, "worker", route(hops("spot_"), 1_000, 2_000)).is_err());
            call(deps.as_mut(), &env, "alice", Trade::SetRouteCodes { codes: vec![2] }).unwrap();
            let policy: crate::trade::Policy =
                from_json(query(deps.as_ref(), env.clone(), QueryMsg::TradePolicy {}).unwrap()).unwrap();
            assert_eq!(policy.route_codes, vec![2]);
            assert!(policy.pairs.is_empty());
        }
    }
}
