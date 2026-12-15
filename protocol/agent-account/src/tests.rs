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
}
