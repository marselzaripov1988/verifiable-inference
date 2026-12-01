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
