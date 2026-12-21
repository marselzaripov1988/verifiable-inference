// Проверка сборки и подписи сделки без сети: настоящий ключ secp256k1
// (DirectSecp256k1Wallet из CosmJS — эталон), подставной LCD.
// Запуск: npm test
import test from "node:test";
import assert from "node:assert/strict";
import { DirectSecp256k1Wallet } from "@cosmjs/proto-signing";
import { Secp256k1, Secp256k1Signature, sha256 } from "@cosmjs/crypto";
import { fromBase64, fromUtf8 } from "@cosmjs/encoding";
import { TxRaw, TxBody, AuthInfo, SignDoc } from "cosmjs-types/cosmos/tx/v1beta1/tx";
import { MsgExecuteContract } from "cosmjs-types/cosmwasm/wasm/v1/tx";

globalThis.window = {};
globalThis.localStorage = { getItem: () => null, setItem() {}, removeItem() {} };
const W = await import("../wallet.js");

const KEY = new Uint8Array(32).fill(7);
const CONTRACT = "axm1fe5dsxm3vcnwjkvlgjk9mkvqnl6ggpay3y3r94hls7g3hz4s68tqcp547r";

async function wallet() {
  const signer = await DirectSecp256k1Wallet.fromKey(KEY, "axm");
  const [acc] = await signer.getAccounts();
  return { id: "keplr", address: acc.address, pubkey: acc.pubkey, signer,
           chainId: "axiome-3", rest: "https://lcd.test", gasPrice: 1.5 };
}

function fakeLcd(log, { code = 0, gasUsed = "200000", account } = {}) {
  return async (url, init = {}) => {
    const path = url.replace("https://lcd.test", "");
    const body = init.body ? JSON.parse(init.body) : undefined;
    log.push({ path, body });
    let d;
    if (path.startsWith("/cosmos/auth/v1beta1/accounts/"))
      d = account || { account: { "@type": "/cosmos.auth.v1beta1.BaseAccount", account_number: "42", sequence: "5" } };
    else if (path === "/cosmos/tx/v1beta1/simulate") d = { gas_info: { gas_used: gasUsed } };
    else if (path === "/cosmos/tx/v1beta1/txs") d = { tx_response: { txhash: "ABC", code, raw_log: code ? "out of gas" : "" } };
    return { ok: true, status: 200, json: async () => d };
  };
}

test("сеть Axiome: префикс, slip44, газ", () => {
  const c = W.chainInfo();
  assert.equal(c.chainId, "axiome-3");
  assert.equal(c.bip44.coinType, 546);
  assert.equal(c.bech32Config.bech32PrefixAccAddr, "axm");
  assert.equal(c.feeCurrencies[0].gasPriceStep.low, 1.5);
  assert.equal(W.chainInfo({ chain_id: "axiome-test" }).chainId, "axiome-test");
});

test("список кошельков: расширения — только найденные, WC — только с projectId", () => {
  globalThis.window = {};
  assert.deepEqual(W.available({}), ["axiome"]);
  globalThis.window = { keplr: {}, cosmostation: { providers: { keplr: {} } } };
  assert.deepEqual(W.available({ wc_project_id: "x" }), ["keplr", "cosmostation", "walletconnect", "axiome"]);
  globalThis.window = {};
});

test("сделка собрана, подписана верно и отправлена", async () => {
  const w = await wallet();
  const log = [];
  const tx = { contract: CONTRACT, msg: { buy: { token_id: "axm1x" } }, funds: [{ denom: "uaxm", amount: "5000000" }] };
  const r = await W.execute(w, tx, "кубик", fakeLcd(log));
  assert.equal(r.txhash, "ABC");
  assert.deepEqual(log.map(l => l.path), [
    `/cosmos/auth/v1beta1/accounts/${w.address}`, "/cosmos/tx/v1beta1/simulate", "/cosmos/tx/v1beta1/txs"]);
  assert.equal(r.gas, 260000);            // 200000 × 1.3
  assert.equal(r.fee, 390000);            // × 1.5 uaxm

  const sent = log[2].body;
  assert.equal(sent.mode, "BROADCAST_MODE_SYNC");
  const raw = TxRaw.decode(fromBase64(sent.tx_bytes));
  const body = TxBody.decode(raw.bodyBytes);
  assert.equal(body.memo, "кубик");
  assert.equal(body.messages[0].typeUrl, "/cosmwasm.wasm.v1.MsgExecuteContract");
  const m = MsgExecuteContract.decode(body.messages[0].value);
  assert.equal(m.sender, w.address);
  assert.equal(m.contract, CONTRACT);
  assert.deepEqual(JSON.parse(fromUtf8(m.msg)), tx.msg);
  assert.deepEqual(m.funds, [{ denom: "uaxm", amount: "5000000" }]);
  const ai = AuthInfo.decode(raw.authInfoBytes);
  assert.equal(ai.signerInfos[0].sequence, 5n);
  assert.equal(ai.fee.gasLimit, 260000n);
  assert.deepEqual(ai.fee.amount, [{ denom: "uaxm", amount: "390000" }]);

  // подпись проверяется тем, что подписано: chain-id и номер счёта 42
  const doc = SignDoc.encode({ bodyBytes: raw.bodyBytes, authInfoBytes: raw.authInfoBytes,
                               chainId: "axiome-3", accountNumber: 42n }).finish();
  const sig = Secp256k1Signature.fromFixedLength(raw.signatures[0]);
  assert.ok(await Secp256k1.verifySignature(sig, sha256(doc), w.pubkey));

  // симуляция ушла без подписи, но с тем же телом
  const simRaw = TxRaw.decode(fromBase64(log[1].body.tx_bytes));
  assert.deepEqual(simRaw.bodyBytes, raw.bodyBytes);
});

test("отказ цепочки — ошибка с причиной, а не «успех»", async () => {
  const w = await wallet();
  await assert.rejects(W.execute(w, { contract: CONTRACT, msg: {} }, "", fakeLcd([], { code: 11 })), /out of gas/);
});

test("номер счёта из vesting-счёта", () => {
  assert.deepEqual(W.accountNumbers({ account: { base_vesting_account: { base_account: { account_number: "9", sequence: "3" } } } }),
                   { accountNumber: 9, sequence: 3 });
});

test("Axiome Wallet без подписанта: execute отказывает", async () => {
  await assert.rejects(W.execute({ id: "axiome" }, { contract: CONTRACT, msg: {} }), /axiomesign/);
});

test("SignDoc туда-обратно в вид WalletConnect", () => {
  const d = { chainId: "axiome-3", accountNumber: 42n, authInfoBytes: new Uint8Array([1, 2]), bodyBytes: new Uint8Array([3]) };
  const wc = W.signDocToWc(d);
  assert.equal(wc.accountNumber, "42");
  assert.deepEqual(W.signDocFromWc(wc), d);
});

test("QR: строка axiomesign:// кодируется в SVG, слишком длинная — null", () => {
  const svg = W.qrSvg("axiomesign://" + "QUJD".repeat(200));
  assert.match(svg, /^<svg/);
  assert.equal(W.qrSvg("x".repeat(5000)), null);
});
