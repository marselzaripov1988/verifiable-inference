use bech32::Variant;
use cosmwasm_schema::cw_serde;
use cosmwasm_std::{Addr, CosmosMsg, Deps, DepsMut, Env, Response, StdResult, Uint128};
use cw_storage_plus::Item;
use prost::Message;

use super::{bad, runtime_authorized, Account, DAY, DENOM};

const POLICY: Item<Policy> = Item::new("ica_policy");
const BANK_SEND: &str = "/cosmos.bank.v1beta1.MsgSend";
const PACKET_TIMEOUT_NS: u64 = 10 * 60 * 1_000_000_000;

#[cw_serde]
pub enum Execute {
    Register {
        connection_id: String,
    },
    Configure {
        connection_id: String,
        remote_account: String,
        recipient: String,
        daily_limit: Uint128,
    },
    Send {
        amount: Uint128,
    },
}

#[cw_serde]
pub struct Policy {
    pub connection_id: String,
    pub remote_account: String,
    pub recipient: String,
    pub daily_limit: Uint128,
    pub spending_day: u64,
    pub spent: Uint128,
}

pub fn execute(
    deps: DepsMut,
    env: &Env,
    sender: &Addr,
    account: &Account,
    action: Execute,
) -> StdResult<Response> {
    let owner = env.contract.address.to_string();
    let seconds = env.block.time.seconds();
    match action {
        Execute::Register { connection_id } => {
            require_owner(sender, account)?;
            validate_connection(&connection_id)?;
            Ok(Response::new()
                .add_message(CosmosMsg::Stargate {
                    type_url: "/ibc.applications.interchain_accounts.controller.v1.MsgRegisterInterchainAccount".into(),
                    value: Register { owner, connection_id }.encode_to_vec().into(),
                })
                .add_attribute("action", "ica_register"))
        }
        Execute::Configure {
            connection_id,
            remote_account,
            recipient,
            daily_limit,
        } => {
            require_owner(sender, account)?;
            validate_connection(&connection_id)?;
            let prefix = address_prefix(&remote_account)?;
            if address_prefix(&recipient)? != prefix || remote_account == recipient {
                return Err(bad(
                    "ICA recipient must be a different address on the same host",
                ));
            }
            let day = seconds / DAY;
            let spent = POLICY
                .may_load(deps.storage)?
                .filter(|policy| policy.spending_day == day)
                .map_or_else(Uint128::zero, |policy| policy.spent);
            POLICY.save(
                deps.storage,
                &Policy {
                    connection_id,
                    remote_account,
                    recipient,
                    daily_limit,
                    spending_day: day,
                    spent,
                },
            )?;
            Ok(Response::new().add_attribute("action", "ica_configure"))
        }
        Execute::Send { amount } => {
            if sender != &account.owner && !runtime_authorized(account, sender, seconds) {
                return Err(bad("active runtime or owner required"));
            }
            if amount.is_zero() {
                return Err(bad("ICA amount must be positive"));
            }
            let mut policy = POLICY.load(deps.storage)?;
            let day = seconds / DAY;
            if policy.spending_day != day {
                policy.spending_day = day;
                policy.spent = Uint128::zero();
            }
            policy.spent = policy.spent.checked_add(amount)?;
            if policy.spent > policy.daily_limit {
                return Err(bad("ICA daily limit exceeded"));
            }
            POLICY.save(deps.storage, &policy)?;
            let bank_send = BankSend {
                from_address: policy.remote_account,
                to_address: policy.recipient,
                amount: vec![Coin {
                    denom: DENOM.into(),
                    amount: amount.to_string(),
                }],
            };
            let transaction = CosmosTx {
                messages: vec![Any {
                    type_url: BANK_SEND.into(),
                    value: bank_send.encode_to_vec(),
                }],
            };
            Ok(Response::new()
                .add_message(CosmosMsg::Stargate {
                    type_url: "/ibc.applications.interchain_accounts.controller.v1.MsgSendTx"
                        .into(),
                    value: SendTx {
                        owner,
                        connection_id: policy.connection_id,
                        packet_data: PacketData {
                            packet_type: 1, // TYPE_EXECUTE_TX
                            data: transaction.encode_to_vec(),
                        },
                        relative_timeout: PACKET_TIMEOUT_NS,
                    }
                    .encode_to_vec()
                    .into(),
                })
                .add_attribute("action", "ica_send")
                .add_attribute("amount", amount))
        }
    }
}

pub fn query(deps: Deps) -> StdResult<Option<Policy>> {
    POLICY.may_load(deps.storage)
}

fn require_owner(sender: &Addr, account: &Account) -> StdResult<()> {
    if sender != &account.owner {
        return Err(bad("owner required"));
    }
    Ok(())
}

fn validate_connection(value: &str) -> StdResult<()> {
    let sequence = value
        .strip_prefix("connection-")
        .and_then(|sequence| sequence.parse::<u64>().ok());
    if sequence.map_or(true, |sequence| format!("connection-{sequence}") != value) {
        return Err(bad("invalid ICA connection ID"));
    }
    Ok(())
}

fn address_prefix(address: &str) -> StdResult<String> {
    let (prefix, data, encoding) =
        bech32::decode(address).map_err(|_| bad("invalid ICA address"))?;
    if prefix.is_empty()
        || data.is_empty()
        || encoding != Variant::Bech32
        || address.bytes().any(|byte| byte.is_ascii_uppercase())
    {
        return Err(bad("invalid ICA address"));
    }
    Ok(prefix)
}

// Field numbers follow the Cosmos SDK bank and ibc-go v8 protobuf definitions.
#[derive(Message)]
struct Register {
    #[prost(string, tag = "1")]
    owner: String,
    #[prost(string, tag = "2")]
    connection_id: String,
}

#[derive(Message)]
struct SendTx {
    #[prost(string, tag = "1")]
    owner: String,
    #[prost(string, tag = "2")]
    connection_id: String,
    #[prost(message, required, tag = "3")]
    packet_data: PacketData,
    #[prost(uint64, tag = "4")]
    relative_timeout: u64,
}

#[derive(Message)]
struct PacketData {
    #[prost(int32, tag = "1")]
    packet_type: i32,
    #[prost(bytes, tag = "2")]
    data: Vec<u8>,
}

#[derive(Message)]
struct CosmosTx {
    #[prost(message, repeated, tag = "1")]
    messages: Vec<Any>,
}

#[derive(Message)]
struct Any {
    #[prost(string, tag = "1")]
    type_url: String,
    #[prost(bytes, tag = "2")]
    value: Vec<u8>,
}

#[derive(Message)]
struct BankSend {
    #[prost(string, tag = "1")]
    from_address: String,
    #[prost(string, tag = "2")]
    to_address: String,
    #[prost(message, repeated, tag = "3")]
    amount: Vec<Coin>,
}

#[derive(Message)]
struct Coin {
    #[prost(string, tag = "1")]
    denom: String,
    #[prost(string, tag = "2")]
    amount: String,
}
