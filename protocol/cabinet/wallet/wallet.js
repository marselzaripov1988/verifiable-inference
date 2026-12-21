// Подключение кошельков к кабинету «Кубика».
//
// Сеть Axiome — Cosmos (axiome-3, адреса axm1…), поэтому кошельки здесь
// космосовские, не EVM:
//
//   keplr        — расширение Keplr и встроенный браузер Keplr Mobile
//   leap         — расширение Leap и встроенный браузер Leap Mobile
//   cosmostation — расширение Cosmostation (его Keplr-совместимый провайдер)
//   walletconnect — Keplr / Leap / Cosmostation на телефоне через WalletConnect v2.
//                   Единственный путь изнутри Telegram, кроме Axiome Wallet
//   axiome       — Axiome Wallet: строка axiomesign:// (Axiome Connect).
//                   Подписывает только execute; кабинет её уже умеет
//
// Ключей модуль не видит: подписывает кошелёк. Модуль только собирает
// сделку (MsgExecuteContract), просит подпись и отправляет её в RPC.
//
// Сделку собирает сам модуль, а не SigningCosmWasmClient: тот тянет все
// типы Cosmos (~1,6 МБ). Номер счёта, симуляция газа и отправка идут через
// LCD (тот же, что читает кабинет), RPC не нужен.
//
// Сборка: npm run build → ../static/wallet.js (+ чанки). Страница грузит
// её как <script type="module">, WalletConnect подгружается лениво.

import { fromBase64, toBase64, toUtf8 } from "@cosmjs/encoding";
import qrcode from "qrcode-generator";
import { MsgExecuteContract } from "cosmjs-types/cosmwasm/wasm/v1/tx";
import { AuthInfo, SignDoc, TxBody, TxRaw } from "cosmjs-types/cosmos/tx/v1beta1/tx";
import { PubKey } from "cosmjs-types/cosmos/crypto/secp256k1/keys";
import { SignMode } from "cosmjs-types/cosmos/tx/signing/v1beta1/signing";

// --- сеть ----------------------------------------------------------------

// Данные из cosmos/chain-registry (axiome/chain.json): slip44 546,
// префикс axm, газ от 1.5 uaxm — при меньшем валидаторы сделку не берут.
export function chainInfo(cfg = {}) {
  const chainId = cfg.chain_id || "axiome-3";
  const rpc = cfg.rpc || "https://api-chain.axiomechain.org";
  const rest = cfg.rest || "https://axm-lcd.trickle.pro";
  const axm = { coinDenom: "AXM", coinMinimalDenom: "uaxm", coinDecimals: 6 };
  const p = "axm";
  return {
    chainId, chainName: "Axiome", rpc, rest,
    bip44: { coinType: 546 },
    bech32Config: {
      bech32PrefixAccAddr: p, bech32PrefixAccPub: p + "pub",
      bech32PrefixValAddr: p + "valoper", bech32PrefixValPub: p + "valoperpub",
      bech32PrefixConsAddr: p + "valcons", bech32PrefixConsPub: p + "valconspub",
    },
    currencies: [axm],
    stakeCurrency: axm,
    feeCurrencies: [{ ...axm, gasPriceStep: { low: 1.5, average: 1.65, high: 7.4 } }],
    features: ["cosmwasm"],
  };
}

export const GAS_PRICE = "1.5uaxm";

// --- какие кошельки есть на этой странице -----------------------------------

const injected = {
  keplr: () => window.keplr,
  leap: () => window.leap,
  cosmostation: () => window.cosmostation?.providers?.keplr,
};

export const WALLETS = {
  keplr: { title: "Keplr", kind: "injected", install: "https://www.keplr.app/get" },
  leap: { title: "Leap", kind: "injected", install: "https://www.leapwallet.io/download" },
  cosmostation: { title: "Cosmostation", kind: "injected", install: "https://cosmostation.io/products/cosmostation_extension" },
  walletconnect: { title: "WalletConnect (Keplr, Leap, Cosmostation на телефоне)", kind: "wc" },
  axiome: { title: "Axiome Wallet", kind: "axiomesign" },
};

// Мобильные кошельки открываются ссылкой с URI WalletConnect.
export const WC_APPS = {
  keplr: { title: "Keplr", link: uri => "keplrwallet://wcV2?" + encodeURIComponent(uri) },
  leap: { title: "Leap", link: uri => "leapcosmos://wcV2?" + encodeURIComponent(uri) },
  cosmostation: { title: "Cosmostation", link: uri => "cosmostation://wc?" + encodeURIComponent(uri) },
};

export function inTelegram() {
  return !!(window.Telegram?.WebApp?.initData);
}

// Что показывать в списке: расширения — только если найдены; WalletConnect —
// если сервер дал projectId; Axiome Wallet — всегда.
export function available(cfg = {}) {
  const out = [];
  for (const id of ["keplr", "leap", "cosmostation"]) {
    if (injected[id]()) out.push(id);
  }
  if (cfg.wc_project_id) out.push("walletconnect");
  out.push("axiome");
  return out;
}

// --- подключение -----------------------------------------------------------

// Подключённый кошелёк: { id, address, signer?, client?, sign(tx) }.
// Для axiome signer нет: сделка уходит строкой axiomesign://.
export async function connect(id, cfg = {}, ui = {}) {
  const info = chainInfo(cfg);
  if (id === "axiome") {
    return { id, address: ui.address || null, title: WALLETS.axiome.title };
  }
  let signer;
  if (id in injected) {
    const w = injected[id]();
    if (!w) throw new Error(`${WALLETS[id].title} не найден на этой странице. Установите расширение или откройте кабинет во встроенном браузере кошелька.`);
    try { await w.experimentalSuggestChain(info); }
    catch (e) { /* уже добавлена или кошелёк не умеет — пробуем включить */ }
    await w.enable(info.chainId);
    // Только direct-подписант: Ledger (только amino) здесь не поддержан.
    signer = w.getOfflineSigner(info.chainId);
  } else if (id === "walletconnect") {
    const wc = await import("./wc.js");
    signer = await wc.connect(info, cfg.wc_project_id, ui);
  } else {
    throw new Error("неизвестный кошелёк " + id);
  }
  const [acc] = await signer.getAccounts();
  if (!acc || !acc.address.startsWith("axm1")) throw new Error("кошелёк не дал адрес axm1…");
  if (typeof signer.signDirect !== "function") throw new Error("кошелёк умеет только amino-подпись (Ledger?) — подпишите через Axiome Wallet или axmd");
  return {
    id, address: acc.address, pubkey: acc.pubkey, title: WALLETS[id].title, signer,
    chainId: info.chainId, rest: info.rest, gasPrice: parseFloat(cfg.gas_price || GAS_PRICE),
    disconnect: signer.disconnect ? () => signer.disconnect() : () => {},
  };
}

// --- сделка ------------------------------------------------------------------

async function lcd(rest, path, body, fetchFn = fetch) {
  const r = await fetchFn(rest + path, body === undefined ? {} : {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
  });
  const d = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(d.message || ("LCD ответил " + r.status));
  return d;
}

// BaseAccount может лежать внутри других видов счёта (vesting и т.п.).
export function accountNumbers(d) {
  let a = d.account || {};
  while (a && !("account_number" in a)) a = a.base_account || a.base_vesting_account;
  if (!a) throw new Error("счёт не разобран");
  return { accountNumber: Number(a.account_number || 0), sequence: Number(a.sequence || 0) };
}

export function bodyBytes(sender, tx, memo = "") {
  const value = MsgExecuteContract.encode(MsgExecuteContract.fromPartial({
    sender, contract: tx.contract, msg: toUtf8(JSON.stringify(tx.msg)),
    funds: (tx.funds || []).map(c => ({ denom: c.denom, amount: String(c.amount) })),
  })).finish();
  return TxBody.encode(TxBody.fromPartial({
    messages: [{ typeUrl: "/cosmwasm.wasm.v1.MsgExecuteContract", value }], memo,
  })).finish();
}

export function authInfo(pubkey, sequence, gas, gasPrice) {
  const pk = { typeUrl: "/cosmos.crypto.secp256k1.PubKey", value: PubKey.encode({ key: pubkey }).finish() };
  return AuthInfo.encode(AuthInfo.fromPartial({
    signerInfos: [{ publicKey: pk, modeInfo: { single: { mode: SignMode.SIGN_MODE_DIRECT } }, sequence: BigInt(sequence) }],
    fee: { amount: [{ denom: "uaxm", amount: String(Math.ceil(gas * gasPrice)) }], gasLimit: BigInt(gas) },
  })).finish();
}

export function feeFor(gasUsed, gasPrice, adjust = 1.3) {
  const gas = Math.ceil(Number(gasUsed) * adjust);
  return { gas, amount: Math.ceil(gas * gasPrice) };
}

// Подписать и отправить tx = { contract, msg, funds } от подключённого
// кошелька. Возвращает { txhash, gas, fee }. Сделка проверяется
// симуляцией до подписи: ошибку контракта человек видит без подписи.
export async function execute(wallet, tx, memo = "", fetchFn = fetch) {
  if (!wallet.signer) throw new Error("этот кошелёк подписывает строкой axiomesign://");
  const { address, pubkey, chainId, rest, gasPrice } = wallet;
  const { accountNumber, sequence } = accountNumbers(
    await lcd(rest, `/cosmos/auth/v1beta1/accounts/${address}`, undefined, fetchFn)
      .catch(e => { throw new Error("на счёте ещё не было монет — пополните его AXM (" + e.message + ")"); }));
  const body = bodyBytes(address, tx, memo);
  const simRaw = TxRaw.encode(TxRaw.fromPartial({
    bodyBytes: body, authInfoBytes: authInfo(pubkey, sequence, 0, 0), signatures: [new Uint8Array(0)],
  })).finish();
  const sim = await lcd(rest, "/cosmos/tx/v1beta1/simulate", { tx_bytes: toBase64(simRaw) }, fetchFn);
  const { gas, amount } = feeFor(sim.gas_info.gas_used, gasPrice);
  const doc = SignDoc.fromPartial({
    bodyBytes: body, authInfoBytes: authInfo(pubkey, sequence, gas, gasPrice),
    chainId, accountNumber: BigInt(accountNumber),
  });
  const { signed, signature } = await wallet.signer.signDirect(address, doc);
  const raw = TxRaw.encode(TxRaw.fromPartial({
    bodyBytes: signed.bodyBytes, authInfoBytes: signed.authInfoBytes,
    signatures: [fromBase64(signature.signature)],
  })).finish();
  const res = await lcd(rest, "/cosmos/tx/v1beta1/txs",
    { tx_bytes: toBase64(raw), mode: "BROADCAST_MODE_SYNC" }, fetchFn);
  const t = res.tx_response || {};
  if (Number(t.code || 0) !== 0) throw new Error("сделка отклонена: " + (t.raw_log || "код " + t.code));
  return { txhash: t.txhash, gas, fee: amount };
}

// Для тестов и WalletConnect: перевод SignDoc в JSON-вид WalletConnect.
export function signDocToWc(doc) {
  return {
    chainId: doc.chainId,
    accountNumber: String(doc.accountNumber),
    authInfoBytes: toBase64(doc.authInfoBytes),
    bodyBytes: toBase64(doc.bodyBytes),
  };
}
export function signDocFromWc(doc) {
  return {
    chainId: doc.chainId,
    accountNumber: BigInt(doc.accountNumber),
    authInfoBytes: fromBase64(doc.authInfoBytes),
    bodyBytes: fromBase64(doc.bodyBytes),
  };
}

// QR-код строкой SVG: строка axiomesign:// сканируется из Axiome Connect
// (так в документации Axiome), ссылка WalletConnect — камерой кошелька.
// Слишком длинный текст — null.
export function qrSvg(text) {
  try {
    const q = qrcode(0, "L");
    q.addData(text, "Byte");
    q.make();
    return q.createSvgTag({ cellSize: 4, margin: 2, scalable: true });
  } catch (e) { return null; }
}
