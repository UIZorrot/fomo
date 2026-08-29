import 'dotenv/config';
import { createHmac } from 'node:crypto';
import {
  createPublicClient,
  createWalletClient,
  defineChain,
  encodeFunctionData,
  formatUnits,
  http,
  isAddress,
  parseEther,
  parseGwei,
  type Address,
  type Hex,
} from 'viem';
import { privateKeyToAccount } from 'viem/accounts';
import { base, bsc } from 'viem/chains';

const NATIVE_TOKEN = '0xEeeeeEeeeEeEeeEeEeEeeEEEeeeeEeeeeeeeEEeE' as Address;
// Sanity ceiling only (typo guard). TRADE_SLIPPAGE_PERCENT from .env is authoritative.
const ABSOLUTE_MAX_SLIPPAGE_BPS = 5_000;
const MAX_ATTEMPTS = 3;
const RECEIPT_TIMEOUT_MS = 90_000;

const robinhood = defineChain({
  id: 4663,
  name: 'Robinhood Chain',
  nativeCurrency: { name: 'Ether', symbol: 'ETH', decimals: 18 },
  rpcUrls: { default: { http: ['https://rpc.mainnet.chain.robinhood.com/'] } },
  blockExplorers: { default: { name: 'Robinhood Chain Explorer', url: 'https://robinhoodchain.blockscout.com' } },
});

const balanceOfAbi = [{
  type: 'function',
  name: 'balanceOf',
  stateMutability: 'view',
  inputs: [{ name: 'owner', type: 'address' }],
  outputs: [{ name: 'balance', type: 'uint256' }],
}] as const;

const decimalsAbi = [{
  type: 'function',
  name: 'decimals',
  stateMutability: 'view',
  inputs: [],
  outputs: [{ type: 'uint8' }],
}] as const;

const allowanceAbi = [{
  type: 'function', name: 'allowance', stateMutability: 'view',
  inputs: [{ name: 'owner', type: 'address' }, { name: 'spender', type: 'address' }],
  outputs: [{ type: 'uint256' }],
}] as const;

const approveAbi = [{
  type: 'function', name: 'approve', stateMutability: 'nonpayable',
  inputs: [{ name: 'spender', type: 'address' }, { name: 'amount', type: 'uint256' }],
  outputs: [{ type: 'bool' }],
}] as const;

type ChainKey = 'base' | 'bsc' | 'robinhood';
type ChainConfig = {
  chain: typeof base | typeof bsc | typeof robinhood;
  rpcUrl: string;
  writeRpcUrl: string;
  nativeSymbol: 'ETH' | 'BNB';
  usdToken: Address;
};

const USD_QUOTE_TOKENS: Record<ChainKey, Address> = {
  base: '0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913',
  bsc: '0x8AC76a51cc950d9822D68b83fE1Ad97B32Cd580d',
  robinhood: '0x5fc5360d0400a0fd4f2af552add042d716f1d168',
};

type SwapQuote = {
  provider: 'okx' | '1inch';
  buyAmount: string;
  minBuyAmount?: string;
  priceImpactPercent?: string;
  liquiditySources?: string[];
  transaction: {
    to: Address;
    data: Hex;
    value?: string;
    gas?: string;
    gasPrice?: string;
  };
};

class BroadcastIndeterminateError extends Error {
  constructor(readonly hash: Hex, cause: unknown) {
    super(`Transaction ${hash} was broadcast but its receipt could not be confirmed. Do not retry automatically.`);
    this.cause = cause;
  }
}

function requiredEnv(name: string): string {
  const value = process.env[name]?.trim();
  if (!value) throw new Error(`Missing ${name}. Copy .env.example to .env and fill it locally.`);
  return value;
}

function booleanEnv(name: string, fallback: boolean): boolean {
  const value = process.env[name]?.trim().toLowerCase();
  if (!value) return fallback;
  if (value === 'true') return true;
  if (value === 'false') return false;
  throw new Error(`${name} must be true or false.`);
}

function configuredSlippageBps(): number {
  const raw = process.env.TRADE_SLIPPAGE_PERCENT?.trim() || '6';
  if (!/^\d+(\.\d+)?$/.test(raw)) throw new Error('TRADE_SLIPPAGE_PERCENT must be a positive percentage.');
  const percent = Number(raw);
  if (!Number.isFinite(percent) || percent <= 0 || percent > ABSOLUTE_MAX_SLIPPAGE_BPS / 100) {
    throw new Error(`TRADE_SLIPPAGE_PERCENT must be greater than 0 and no more than ${ABSOLUTE_MAX_SLIPPAGE_BPS / 100}.`);
  }
  const bps = Math.round(percent * 100);
  if (bps < 1 || bps > ABSOLUTE_MAX_SLIPPAGE_BPS) {
    throw new Error(`TRADE_SLIPPAGE_PERCENT is too small or exceeds ${ABSOLUTE_MAX_SLIPPAGE_BPS / 100}%.`);
  }
  return bps;
}

const ALCHEMY_NETWORKS: Record<ChainKey, string> = {
  base: 'base-mainnet',
  bsc: 'bnb-mainnet',
  robinhood: 'robinhood-mainnet',
};

function alchemyRpcFor(key: ChainKey): string | undefined {
  const configured = process.env.ALCHEMY_RPC_URL?.trim();
  if (!configured) return undefined;

  if (/^[A-Za-z0-9_-]+$/.test(configured)) {
    return `https://${ALCHEMY_NETWORKS[key]}.g.alchemy.com/v2/${configured}`;
  }

  let url: URL;
  try {
    url = new URL(configured);
  } catch {
    throw new Error('ALCHEMY_RPC_URL must be an Alchemy API key or HTTPS JSON-RPC URL.');
  }

  const match = url.hostname.match(/^[a-z0-9-]+\.g\.alchemy\.com$/i);
  const path = url.pathname.match(/^\/v2\/([^/]+)\/?$/);
  if (url.protocol !== 'https:' || !match || !path) {
    throw new Error('ALCHEMY_RPC_URL must be an Alchemy API key or use https://<network>.g.alchemy.com/v2/<API_KEY>.');
  }
  return `https://${ALCHEMY_NETWORKS[key]}.g.alchemy.com/v2/${path[1]}`;
}

function readRpc(key: ChainKey, envName: string, fallback: string): string {
  return process.env[envName]?.trim() || alchemyRpcFor(key) || fallback;
}

function writeRpc(readRpcUrl: string, envName: string, key: ChainKey): string {
  const configured = process.env[envName]?.trim();
  if (configured) return configured;

  const alchemyRpc = alchemyRpcFor(key);
  if (alchemyRpc && booleanEnv('REQUIRE_PRIVATE_RPC', true)) {
    throw new Error(`ALCHEMY_RPC_URL provides an authenticated standard RPC, not a private transaction relay. Set ${envName} to a true private-broadcast endpoint, or explicitly set REQUIRE_PRIVATE_RPC=false to allow standard Alchemy broadcasting.`);
  }
  if (alchemyRpc) return alchemyRpc;

  if (booleanEnv('REQUIRE_PRIVATE_RPC', true)) {
    throw new Error(`Missing ${envName}. Automatic buys require a provider-specific private transaction RPC to reduce public-mempool MEV exposure.`);
  }
  return readRpcUrl;
}

function parseArgs(argv: string[]) {
  const values = new Map<string, string>();
  let dryRun = false;
  let sellAll = false;
  for (let i = 0; i < argv.length;) {
    const key = argv[i];
    if (key === '--dry-run') {
      dryRun = true;
      i += 1;
      continue;
    }
    if (key === '--sell-all') {
      sellAll = true;
      i += 1;
      continue;
    }
    const value = argv[i + 1];
    if (!key?.startsWith('--') || !value || value.startsWith('--')) {
      throw new Error('Usage: npm run buy -- --chain base|bsc|robinhood --token 0x... (--amount 0.01 | --amount-usd 100 | --sell-all | --sell-percent 50) [--slippage-bps 600] [--dry-run]');
    }
    values.set(key.slice(2), value);
    i += 2;
  }

  const chain = values.get('chain');
  const token = values.get('token');
  const amount = values.get('amount');
  const amountUsd = values.get('amount-usd');
  const sellPercentRaw = values.get('sell-percent');
  const configuredMaxSlippageBps = configuredSlippageBps();
  const slippageBps = Number(values.get('slippage-bps') ?? configuredMaxSlippageBps);

  let sellPercent: number | undefined;
  if (sellAll && sellPercentRaw !== undefined) {
    throw new Error('--sell-all cannot be combined with --sell-percent.');
  }
  if (sellAll) sellPercent = 100;
  if (sellPercentRaw !== undefined) {
    const value = Number(sellPercentRaw);
    if (!Number.isInteger(value) || value < 1 || value > 100) {
      throw new Error('--sell-percent must be an integer from 1 to 100.');
    }
    sellPercent = value;
  }

  if (chain !== 'base' && chain !== 'bsc' && chain !== 'robinhood') throw new Error('--chain must be base, bsc, or robinhood.');
  if (!token || !isAddress(token)) throw new Error('--token must be a valid EVM token contract address.');
  if (sellPercent !== undefined && (amount !== undefined || amountUsd !== undefined)) {
    throw new Error('--sell-all/--sell-percent cannot be combined with --amount or --amount-usd.');
  }
  if (sellPercent === undefined && (amount === undefined) === (amountUsd === undefined)) {
    throw new Error('Specify exactly one of --amount, --amount-usd, --sell-all, or --sell-percent.');
  }
  if (amount && (!/^\d+(\.\d+)?$/.test(amount) || parseEther(amount) <= 0n)) {
    throw new Error('--amount must be a positive ETH/BNB amount.');
  }
  if (amountUsd && (!/^\d+(\.\d+)?$/.test(amountUsd) || Number(amountUsd) <= 0)) {
    throw new Error('--amount-usd must be a positive USD amount.');
  }
  if (!Number.isInteger(slippageBps) || slippageBps < 1 || slippageBps > configuredMaxSlippageBps) {
    throw new Error(`--slippage-bps must be an integer from 1 to ${configuredMaxSlippageBps} (${configuredMaxSlippageBps / 100}%).`);
  }
  return { chain: chain as ChainKey, token: token as Address, amount, amountUsd, slippageBps, dryRun, sellPercent };
}

function chainConfig(key: ChainKey, requireWriteRpc: boolean): ChainConfig {
  if (key === 'base') {
    const rpcUrl = readRpc(key, 'BASE_RPC_URL', 'https://mainnet.base.org');
    return { chain: base, rpcUrl, writeRpcUrl: requireWriteRpc ? writeRpc(rpcUrl, 'BASE_PRIVATE_RPC_URL', key) : rpcUrl, nativeSymbol: 'ETH', usdToken: USD_QUOTE_TOKENS.base };
  }
  if (key === 'bsc') {
    const rpcUrl = readRpc(key, 'BSC_RPC_URL', 'https://bsc-dataseed.bnbchain.org');
    return { chain: bsc, rpcUrl, writeRpcUrl: requireWriteRpc ? writeRpc(rpcUrl, 'BSC_PRIVATE_RPC_URL', key) : rpcUrl, nativeSymbol: 'BNB', usdToken: USD_QUOTE_TOKENS.bsc };
  }
  const rpcUrl = readRpc(key, 'ROBINHOOD_RPC_URL', 'https://rpc.mainnet.chain.robinhood.com/');
  return { chain: robinhood, rpcUrl, writeRpcUrl: requireWriteRpc ? writeRpc(rpcUrl, 'ROBINHOOD_PRIVATE_RPC_URL', key) : rpcUrl, nativeSymbol: 'ETH', usdToken: USD_QUOTE_TOKENS.robinhood };
}

type QuoteArgs = {
  chainId: number;
  fromToken: Address;
  token: Address;
  amountWei: bigint;
  taker: Address;
  slippageBps: number;
};

function collectDexNames(value: unknown): string[] {
  const names = new Set<string>();
  const walk = (entry: unknown) => {
    if (Array.isArray(entry)) return entry.forEach(walk);
    if (!entry || typeof entry !== 'object') return;
    const object = entry as Record<string, unknown>;
    if (typeof object.dexName === 'string') names.add(object.dexName);
    for (const nested of Object.values(object)) walk(nested);
  };
  walk(value);
  return [...names];
}

function collectProtocolNames(value: unknown): string[] {
  const names = new Set<string>();
  const walk = (entry: unknown) => {
    if (Array.isArray(entry)) return entry.forEach(walk);
    if (!entry || typeof entry !== 'object') return;
    const object = entry as Record<string, unknown>;
    if (typeof object.name === 'string') names.add(object.name);
    for (const nested of Object.values(object)) walk(nested);
  };
  walk(value);
  return [...names];
}

function okxHeaders(requestPathWithQuery: string): HeadersInit {
  const key = requiredEnv('OKX_API_KEY');
  const secret = requiredEnv('OKX_SECRET_KEY');
  const passphrase = requiredEnv('OKX_API_PASSPHRASE');
  const timestamp = new Date().toISOString();
  const signature = createHmac('sha256', secret)
    .update(`${timestamp}GET${requestPathWithQuery}`)
    .digest('base64');
  return {
    'Content-Type': 'application/json',
    'OK-ACCESS-KEY': key,
    'OK-ACCESS-SIGN': signature,
    'OK-ACCESS-TIMESTAMP': timestamp,
    'OK-ACCESS-PASSPHRASE': passphrase,
  };
}

async function getOkxQuote(args: QuoteArgs): Promise<SwapQuote> {
  const requestPath = '/api/v6/dex/aggregator/swap';
  const query = new URLSearchParams({
    chainIndex: String(args.chainId),
    fromTokenAddress: args.fromToken,
    toTokenAddress: args.token,
    amount: args.amountWei.toString(),
    swapMode: 'exactIn',
    slippagePercent: String(args.slippageBps / 100),
    // OKX "price impact" is a value-difference check that folds in tax/fees, not
    // pure AMM move. Keep it looser than TRADE_SLIPPAGE so 1% tax memes are not
    // rejected before a quote returns; minReceive still enforces slippage.
    priceImpactProtectionPercent: String(okxPriceImpactProtectionPercent()),
    userWalletAddress: args.taker,
    autoSlippage: 'false',
  }).toString();
  const response = await fetch(`https://web3.okx.com${requestPath}?${query}`, {
    headers: okxHeaders(`${requestPath}?${query}`),
  });
  const body = await response.text();
  if (!response.ok) throw new Error(`OKX swap request failed (${response.status}): ${body.slice(0, 500)}`);
  const envelope = JSON.parse(body) as {
    code?: string; msg?: string; data?: Array<{
      routerResult?: { toTokenAmount?: string; minReceiveAmount?: string; priceImpactPercent?: string; dexRouterList?: unknown };
      tx?: { to?: Address; data?: Hex; value?: string; gas?: string; gasPrice?: string; minReceiveAmount?: string };
    }>;
  };
  const result = envelope.data?.[0];
  const transaction = result?.tx;
  const buyAmount = result?.routerResult?.toTokenAmount;
  if (envelope.code !== '0' || !transaction?.to || !transaction.data || !buyAmount || BigInt(buyAmount) <= 0n) {
    throw new Error(`OKX returned no executable route: ${envelope.msg ?? body.slice(0, 500)}`);
  }
  return {
    provider: 'okx', buyAmount,
    minBuyAmount: transaction.minReceiveAmount ?? result?.routerResult?.minReceiveAmount,
    priceImpactPercent: result?.routerResult?.priceImpactPercent,
    liquiditySources: collectDexNames(result?.routerResult?.dexRouterList),
    transaction: transaction as SwapQuote['transaction'],
  };
}

type OneInchPreQuote = { buyAmount: string; protocols?: unknown };

async function getOneInchPreQuote(args: QuoteArgs): Promise<OneInchPreQuote> {
  const apiKey = requiredEnv('ONEINCH_API_KEY');
  const quoteParams = new URLSearchParams({
    src: args.fromToken,
    dst: args.token,
    amount: args.amountWei.toString(),
    includeProtocols: 'true',
  });
  const quoteResponse = await fetch(`https://api.1inch.com/swap/v6.1/${args.chainId}/quote?${quoteParams}`, {
    headers: { Authorization: `Bearer ${apiKey}` },
  });
  const quoteBody = await quoteResponse.text();
  if (!quoteResponse.ok) throw new Error(`1inch quote request failed (${quoteResponse.status}): ${quoteBody.slice(0, 500)}`);
  const quoteResult = JSON.parse(quoteBody) as { dstAmount?: string; protocols?: unknown };
  if (!quoteResult.dstAmount || BigInt(quoteResult.dstAmount) <= 0n) {
    throw new Error('1inch returned a zero-output quote.');
  }
  return { buyAmount: quoteResult.dstAmount, protocols: quoteResult.protocols };
}

async function getOneInchQuote(args: QuoteArgs): Promise<SwapQuote> {
  const apiKey = requiredEnv('ONEINCH_API_KEY');
  const preQuote = await getOneInchPreQuote(args);
  const minReturn = (BigInt(preQuote.buyAmount) * BigInt(10_000 - args.slippageBps)) / 10_000n;
  if (minReturn <= 0n) throw new Error('1inch calculated a zero minimum return.');

  const params = new URLSearchParams({
    src: args.fromToken,
    dst: args.token,
    amount: args.amountWei.toString(),
    from: args.taker,
    origin: args.taker,
    minReturn: minReturn.toString(),
    includeGas: 'true',
    includeProtocols: 'true',
  });
  const response = await fetch(`https://api.1inch.com/swap/v6.1/${args.chainId}/swap?${params}`, {
    headers: { Authorization: `Bearer ${apiKey}` },
  });
  const body = await response.text();
  if (!response.ok) throw new Error(`1inch swap request failed (${response.status}): ${body.slice(0, 500)}`);
  const result = JSON.parse(body) as {
    dstAmount?: string; minReturnAmount?: string; protocols?: unknown;
    tx?: { to?: Address; data?: Hex; value?: string; gas?: string; gasPrice?: string };
  };
  if (!result.tx?.to || !result.tx.data || !result.dstAmount || BigInt(result.dstAmount) <= 0n) {
    throw new Error('1inch returned an incomplete or zero-output quote.');
  }
  if (BigInt(result.dstAmount) < minReturn) {
    throw new Error('1inch swap quote is below the minimum return required by the transaction.');
  }
  if (result.minReturnAmount && BigInt(result.minReturnAmount) !== minReturn) {
    throw new Error('1inch returned a transaction whose minimum return differs from the requested slippage bound.');
  }
  return {
    // `minReturn` is deliberately derived from this exact pre-quote. The /swap
    // endpoint may refresh dstAmount milliseconds later; comparing minReturn to
    // that different reference can falsely report a > configured-slippage route.
    provider: '1inch', buyAmount: preQuote.buyAmount, minBuyAmount: minReturn.toString(),
    liquiditySources: collectProtocolNames(result.protocols),
    transaction: result.tx as SwapQuote['transaction'],
  };
}

async function getOneInchSpender(chainId: number, apiKey: string): Promise<Address> {
  const response = await fetch(`https://api.1inch.com/swap/v6.1/${chainId}/approve/spender`, {
    headers: { Authorization: `Bearer ${apiKey}` },
  });
  const body = await response.text();
  if (!response.ok) throw new Error(`1inch spender request failed (${response.status}): ${body.slice(0, 500)}`);
  const result = JSON.parse(body) as { address?: string };
  if (!result.address || !isAddress(result.address)) throw new Error('1inch returned an invalid approval spender.');
  return result.address as Address;
}

async function getOkxApproveSpender(chainId: number, token: Address, amountWei: bigint): Promise<Address> {
  const requestPath = '/api/v6/dex/aggregator/approve-transaction';
  const query = new URLSearchParams({
    chainIndex: String(chainId),
    tokenContractAddress: token,
    approveAmount: amountWei.toString(),
  }).toString();
  const response = await fetch(`https://web3.okx.com${requestPath}?${query}`, {
    headers: okxHeaders(`${requestPath}?${query}`),
  });
  const body = await response.text();
  if (!response.ok) throw new Error(`OKX approve-transaction request failed (${response.status}): ${body.slice(0, 500)}`);
  const envelope = JSON.parse(body) as {
    code?: string; msg?: string; data?: Array<{ dexContractAddress?: string }>;
  };
  const spender = envelope.data?.[0]?.dexContractAddress;
  if (envelope.code !== '0' || !spender || !isAddress(spender)) {
    throw new Error(`OKX returned no approval spender: ${envelope.msg ?? body.slice(0, 500)}`);
  }
  return spender as Address;
}

type SellRoutePlan = {
  provider: '1inch' | 'okx';
  spender: Address;
  liquiditySources?: string[];
  quotedBuyAmountRaw?: string;
};

async function planSellRoute(args: QuoteArgs): Promise<SellRoutePlan> {
  const failures: string[] = [];
  try {
    const preQuote = await getOneInchPreQuote(args);
    const spender = await getOneInchSpender(args.chainId, requiredEnv('ONEINCH_API_KEY'));
    return {
      provider: '1inch',
      spender,
      liquiditySources: collectProtocolNames(preQuote.protocols),
      quotedBuyAmountRaw: preQuote.buyAmount,
    };
  } catch (error) {
    failures.push(error instanceof Error ? error.message : String(error));
  }
  try {
    // Confirm OKX can price the sell before approving its spender.
    const quote = await getOkxQuote(args);
    validateQuoteSlippage(quote, args.slippageBps);
    const spender = await getOkxApproveSpender(args.chainId, args.fromToken, args.amountWei);
    return {
      provider: 'okx',
      spender,
      liquiditySources: quote.liquiditySources,
      quotedBuyAmountRaw: quote.buyAmount,
    };
  } catch (error) {
    failures.push(error instanceof Error ? error.message : String(error));
  }
  throw new Error(`No executable sell route: ${failures.join(' | ')}`);
}

async function getQuote(args: QuoteArgs): Promise<SwapQuote> {
  const failures: string[] = [];
  for (const provider of [getOneInchQuote, getOkxQuote]) {
    try {
      const quote = await provider(args);
      validateQuoteSlippage(quote, args.slippageBps);
      return quote;
    } catch (error) {
      failures.push(error instanceof Error ? error.message : String(error));
    }
  }
  throw new Error(`No executable route: ${failures.join(' | ')}`);
}

async function getQuoteFromProvider(args: QuoteArgs, provider: '1inch' | 'okx'): Promise<SwapQuote> {
  const quote = await (provider === '1inch' ? getOneInchQuote(args) : getOkxQuote(args));
  validateQuoteSlippage(quote, args.slippageBps);
  return quote;
}

function okxPriceImpactProtectionPercent(): number {
  const raw = process.env.OKX_PRICE_IMPACT_PROTECTION_PERCENT?.trim();
  if (!raw) return 50;
  const value = Number(raw);
  if (!Number.isFinite(value) || value < 1 || value > 100) {
    throw new Error('OKX_PRICE_IMPACT_PROTECTION_PERCENT must be from 1 to 100.');
  }
  return value;
}

function validateQuoteSlippage(quote: SwapQuote, maxSlippageBps: number) {
  if (!quote.minBuyAmount) {
    throw new Error(`${quote.provider} did not return a minimum receive amount; refusing an unbounded trade.`);
  }
  const expected = BigInt(quote.buyAmount);
  const minimum = BigInt(quote.minBuyAmount);
  if (expected <= 0n || minimum <= 0n || minimum > expected) {
    throw new Error(`${quote.provider} returned an invalid minimum receive amount.`);
  }
  const requiredMinimum = (expected * BigInt(10_000 - maxSlippageBps)) / 10_000n;
  if (minimum < requiredMinimum) {
    throw new Error(`${quote.provider} minimum receive amount permits more than the ${maxSlippageBps / 100}% slippage limit.`);
  }
  // Do not hard-reject on OKX priceImpactPercent: it measures quoted value
  // difference (tax/fees/route), not the TRADE_SLIPPAGE minReceive bound.
}

function asBigInt(value: string | undefined): bigint | undefined {
  return value === undefined ? undefined : BigInt(value);
}

function safeErrorMessage(error: unknown): string {
  const message = error instanceof Error ? error.message : String(error);
  const cause = error instanceof Error && error.cause ? `; cause: ${String(error.cause)}` : '';
  return `${message}${cause}`.split(/\n\n(?:Raw Call Arguments|Request Arguments|Contract Call):/)[0].slice(0, 1_000);
}

function bufferedGasPrice(current: bigint): bigint {
  // A small buffer avoids an EIP-1559 base-fee race between eth_gasPrice and send.
  return (current * 105n) / 100n + 1n;
}

function decimalToUnits(value: string, decimals: number): bigint {
  const [whole, fraction = ''] = value.split('.');
  const paddedFraction = `${fraction}${'0'.repeat(decimals)}`.slice(0, decimals);
  return BigInt(`${whole}${paddedFraction}`);
}

async function main() {
  const input = parseArgs(process.argv.slice(2));
  const config = chainConfig(input.chain, !input.dryRun);
  const privateKey = requiredEnv('TRADE_PRIVATE_KEY');
  if (!/^0x[0-9a-fA-F]{64}$/.test(privateKey)) throw new Error('TRADE_PRIVATE_KEY must be a 32-byte 0x-prefixed private key.');

  const account = privateKeyToAccount(privateKey as Hex);
  const publicClient = createPublicClient({ chain: config.chain, transport: http(config.rpcUrl) });
  const writePublicClient = input.dryRun ? publicClient : createPublicClient({ chain: config.chain, transport: http(config.writeRpcUrl) });
  const walletClient = input.dryRun ? undefined : createWalletClient({ account, chain: config.chain, transport: http(config.writeRpcUrl) });
  const maxGasPrice = process.env.MAX_GAS_PRICE_GWEI ? parseGwei(process.env.MAX_GAS_PRICE_GWEI) : undefined;

  const [readChainId, writeChainId] = await Promise.all([publicClient.getChainId(), writePublicClient.getChainId()]);
  if (readChainId !== config.chain.id || writeChainId !== config.chain.id) {
    throw new Error(`RPC chain-ID mismatch: expected ${config.chain.id}, got read=${readChainId}, write=${writeChainId}. Refusing to sign.`);
  }

  const code = await publicClient.getCode({ address: input.token });
  if (!code || code === '0x') throw new Error('The token address has no deployed contract on the selected chain.');
  const nativeBalance = await publicClient.getBalance({ address: account.address });

  const tokenBalanceBefore = await publicClient.readContract({
    address: input.token, abi: balanceOfAbi, functionName: 'balanceOf', args: [account.address],
  });

  console.log(JSON.stringify({
    status: 'starting', chain: input.chain, buyer: account.address, token: input.token,
    spend: input.sellPercent !== undefined
      ? `${input.sellPercent}% of token balance for native gas asset`
      : input.amount ? `${input.amount} ${config.nativeSymbol}` : `$${input.amountUsd} maximum`,
    slippageBps: input.slippageBps, maxAttempts: input.dryRun ? 1 : MAX_ATTEMPTS, dryRun: input.dryRun,
    sellPercent: input.sellPercent ?? null,
  }));

  let lastError: unknown;
  const maxAttempts = input.dryRun ? 1 : MAX_ATTEMPTS;
  for (let attempt = 1; attempt <= maxAttempts; attempt += 1) {
    try {
      let amountWei: bigint;
      let fromToken: Address = NATIVE_TOKEN;
      let toToken: Address = input.token;
      if (input.sellPercent !== undefined) {
        amountWei = (tokenBalanceBefore * BigInt(input.sellPercent)) / 100n;
        fromToken = input.token;
        toToken = NATIVE_TOKEN;
        if (amountWei <= 0n) throw new Error('No token balance is available to sell.');
      } else if (input.amount) {
        amountWei = parseEther(input.amount);
      } else {
        // A small, read-only native-to-stable quote gives a current conversion rate.
        // Reserve the full configured slippage below the USD ceiling: this avoids
        // spending more than the requested USD cap if native price moves upward.
        const probeWei = 1_000_000_000_000_000n;
        const usdQuote = await getQuote({
          chainId: config.chain.id, fromToken: NATIVE_TOKEN, token: config.usdToken, amountWei: probeWei,
          taker: account.address, slippageBps: input.slippageBps,
        });
        const decimals = await publicClient.readContract({
          address: config.usdToken, abi: decimalsAbi, functionName: 'decimals',
        });
        const desiredUsdRaw = decimalToUnits(input.amountUsd!, Number(decimals));
        if (desiredUsdRaw <= 0n || BigInt(usdQuote.buyAmount) <= 0n) {
          throw new Error('Unable to derive a native-asset USD quote.');
        }
        amountWei = (desiredUsdRaw * probeWei * BigInt(10_000 - input.slippageBps)) /
          (BigInt(usdQuote.buyAmount) * 10_000n);
      }
      if (input.sellPercent === undefined && nativeBalance <= amountWei) throw new Error(`Insufficient ${config.nativeSymbol}: the buy amount must leave gas reserve.`);
      let approvalRequired = false;
      let approvalSpender: Address | undefined;
      let approvalTransactionHash: Hex | undefined;
      let quote: SwapQuote;
      const quoteArgs: QuoteArgs = {
        chainId: config.chain.id, fromToken, token: toToken, amountWei, taker: account.address, slippageBps: input.slippageBps,
      };
      if (input.sellPercent !== undefined) {
        // Prefer 1inch; if it has no sell liquidity, fall back to OKX and approve
        // that provider's spender before requesting executable calldata.
        const sellPlan = await planSellRoute(quoteArgs);
        approvalSpender = sellPlan.spender;
        const allowance = await publicClient.readContract({
          address: input.token, abi: allowanceAbi, functionName: 'allowance', args: [account.address, approvalSpender],
        });
        approvalRequired = allowance < amountWei;
        if (input.dryRun && approvalRequired) {
          console.log(JSON.stringify({
            status: 'simulated', provider: sellPlan.provider, liquiditySources: sellPlan.liquiditySources ?? [],
            sellTokenRaw: amountWei.toString(), sellPercent: input.sellPercent, approvalRequired: true, approvalSpender,
            quotedBuyAmountRaw: sellPlan.quotedBuyAmountRaw ?? null,
          }));
          return;
        }
        if (approvalRequired) {
          if (!walletClient) throw new Error('Transaction client was not initialized.');
          const approvalGasPrice = bufferedGasPrice(await publicClient.getGasPrice());
          if (maxGasPrice !== undefined && approvalGasPrice > maxGasPrice) {
            throw new Error(`Approval gas price ${formatUnits(approvalGasPrice, 9)} gwei exceeds MAX_GAS_PRICE_GWEI.`);
          }
          const approvalData = encodeFunctionData({ abi: approveAbi, functionName: 'approve', args: [approvalSpender, amountWei] });
          await publicClient.call({ account, to: input.token, data: approvalData });
          approvalTransactionHash = await walletClient.writeContract({
            address: input.token, abi: approveAbi, functionName: 'approve', args: [approvalSpender, amountWei], gasPrice: approvalGasPrice,
          });
          const approvalReceipt = await publicClient.waitForTransactionReceipt({ hash: approvalTransactionHash, confirmations: 1, timeout: RECEIPT_TIMEOUT_MS });
          if (approvalReceipt.status !== 'success') throw new Error(`Exact token approval reverted on-chain: ${approvalTransactionHash}`);
        }
        quote = await getQuoteFromProvider(quoteArgs, sellPlan.provider);
      } else {
        quote = await getQuote(quoteArgs);
      }
      const quotedGasPrice = asBigInt(quote.transaction.gasPrice);
      const networkGasPrice = bufferedGasPrice(await publicClient.getGasPrice());
      const gasPrice = quotedGasPrice && quotedGasPrice > networkGasPrice ? quotedGasPrice : networkGasPrice;
      if (maxGasPrice !== undefined && gasPrice !== undefined && gasPrice > maxGasPrice) {
        throw new Error(`Quoted gas price ${formatUnits(gasPrice, 9)} gwei exceeds MAX_GAS_PRICE_GWEI.`);
      }

      const transactionValue = asBigInt(quote.transaction.value) ?? 0n;
      if (input.sellPercent === undefined && transactionValue !== amountWei) {
        throw new Error(`Swap calldata value ${transactionValue} does not exactly match native input ${amountWei}.`);
      }
      if (input.sellPercent !== undefined && transactionValue !== 0n) {
        throw new Error(`Token sell calldata must not attach native value (received ${transactionValue}).`);
      }
      const request = {
        account,
        to: quote.transaction.to,
        data: quote.transaction.data,
        value: transactionValue,
        gas: asBigInt(quote.transaction.gas),
        gasPrice,
      } as const;
      const { gas: _gas, gasPrice: _gasPrice, ...simulationRequest } = request;
      if (input.dryRun) {
        if (!approvalRequired) await publicClient.call(simulationRequest); // catches most reverts before signing/broadcasting
        console.log(JSON.stringify({
          status: 'simulated', provider: quote.provider, liquiditySources: quote.liquiditySources ?? [],
          spendNativeRaw: input.sellPercent === undefined ? amountWei.toString() : null,
          sellTokenRaw: input.sellPercent !== undefined ? amountWei.toString() : null,
          sellPercent: input.sellPercent ?? null,
          approvalRequired, approvalSpender: approvalSpender ?? null, estimatedUsdCap: input.amountUsd ?? null,
          quotedBuyAmountRaw: quote.buyAmount, minimumBuyAmountRaw: quote.minBuyAmount ?? null,
        }));
        return;
      }
      if (!walletClient) throw new Error('Transaction client was not initialized.');
      await publicClient.call(simulationRequest); // catches most reverts before signing/broadcasting
      const hash = await walletClient.sendTransaction(request);

      let receipt;
      try {
        receipt = await publicClient.waitForTransactionReceipt({ hash, confirmations: 1, timeout: RECEIPT_TIMEOUT_MS });
      } catch (error) {
        throw new BroadcastIndeterminateError(hash, error);
      }
      if (receipt.status !== 'success') throw new Error(`Transaction reverted on-chain: ${hash}`);

      const tokenBalanceAfter = await publicClient.readContract({
        address: input.token, abi: balanceOfAbi, functionName: 'balanceOf', args: [account.address],
      });
      const nativeBalanceAfter = await publicClient.getBalance({ address: account.address });
      console.log(JSON.stringify({
        status: 'success', attempt, transactionHash: hash, blockNumber: receipt.blockNumber.toString(),
        provider: quote.provider,
        liquiditySources: quote.liquiditySources ?? [],
        spentNativeRaw: input.sellPercent === undefined ? amountWei.toString() : null,
        estimatedUsdCap: input.amountUsd ?? null,
        tokensReceivedRaw: input.sellPercent === undefined ? (tokenBalanceAfter - tokenBalanceBefore).toString() : null,
        tokensSoldRaw: input.sellPercent !== undefined ? (tokenBalanceBefore - tokenBalanceAfter).toString() : null,
        sellPercent: input.sellPercent ?? null,
        netNativeBalanceChangeRaw: input.sellPercent !== undefined ? (nativeBalanceAfter - nativeBalance).toString() : null,
        approvalTransactionHash: approvalTransactionHash ?? null,
        quotedBuyAmountRaw: quote.buyAmount,
        minimumBuyAmountRaw: quote.minBuyAmount ?? null,
      }));
      return;
    } catch (error) {
      if (error instanceof BroadcastIndeterminateError) {
        console.error(JSON.stringify({ status: 'indeterminate', transactionHash: error.hash, error: safeErrorMessage(error) }));
        process.exitCode = 2;
        return;
      }
      lastError = error;
      console.error(JSON.stringify({ status: 'attempt_failed', attempt, error: safeErrorMessage(error) }));
      if (input.dryRun) break;
    }
  }
  throw new Error(`Trade failed after ${maxAttempts} attempt${maxAttempts === 1 ? '' : 's'}: ${safeErrorMessage(lastError)}`);
}

main().catch((error) => {
  console.error(JSON.stringify({ status: 'failed', error: safeErrorMessage(error) }));
  process.exitCode = 1;
});
