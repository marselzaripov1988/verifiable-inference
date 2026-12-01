use super::*;
use cosmwasm_std::testing::{mock_dependencies, mock_env, mock_info};
use cosmwasm_std::{coin, from_json};

fn endpoint(path: &str) -> Endpoint {
    Endpoint {
        host: "agent.example.org".into(),
        path: path.into(),
    }
}

fn resolve(deps: Deps) -> Option<Record> {
    from_json(
        query(
            deps,
            mock_env(),
            QueryMsg::Resolve {
                name: "demo".into(),
            },
        )
        .unwrap(),
    )
    .unwrap()
}

#[test]
fn transfer_preserves_destination_and_revokes_old_owner() {
    let mut deps = mock_dependencies();
    assert_eq!(resolve(deps.as_ref()), None);
    let register = ExecuteMsg::Register {
        name: "demo".into(),
        endpoint: endpoint("/v1"),
    };
    let mut call = |sender, msg| execute(deps.as_mut(), mock_env(), mock_info(sender, &[]), msg);
    call("alice", register.clone()).unwrap();
    let duplicate = call("bob", register).unwrap_err();
    assert!(duplicate.to_string().contains("already registered"));

    let transfer = ExecuteMsg::Transfer {
        name: "demo".into(),
        recipient: "bob".into(),
    };
    assert!(call("eve", transfer.clone()).is_err());
    call("alice", transfer).unwrap();
    assert_eq!(
        resolve(deps.as_ref()),
        Some(Record {
            owner: Addr::unchecked("bob"),
            endpoint: endpoint("/v1")
        })
    );
    let update = ExecuteMsg::Update {
        name: "demo".into(),
        endpoint: endpoint("/v2"),
    };
    assert!(execute(
        deps.as_mut(),
        mock_env(),
        mock_info("alice", &[]),
        update.clone()
    )
    .is_err());
    execute(deps.as_mut(), mock_env(), mock_info("bob", &[]), update).unwrap();
    assert_eq!(resolve(deps.as_ref()).unwrap().endpoint, endpoint("/v2"));
}

#[test]
fn rejects_aliases_malformed_targets_and_attached_funds() {
    for label in [
        "",
        "DEMO",
        "-demo",
        "demo-",
        "demo.test",
        "домен",
        &"a".repeat(64),
    ] {
        assert!(check_name(label).is_err(), "{label}");
    }
    for host in [
        "localhost",
        "127.0.0.1",
        "example.org:443",
        "user@example.org",
        "example.org.",
    ] {
        assert!(check_endpoint(&Endpoint {
            host: host.into(),
            path: "/".into()
        })
        .is_err());
    }
    for path in [
        "",
        "v1",
        "//outside.example",
        "/%0A",
        "/\r\n",
        "/?token=secret",
        "/\\bad",
    ] {
        assert!(check_endpoint(&endpoint(path)).is_err(), "{path:?}");
    }
    let mut deps = mock_dependencies();
    assert!(execute(
        deps.as_mut(),
        mock_env(),
        mock_info("alice", &[coin(1, "uaxm")]),
        ExecuteMsg::Register {
            name: "demo".into(),
            endpoint: endpoint("/")
        },
    )
    .is_err());
    assert_eq!(resolve(deps.as_ref()), None);
}
