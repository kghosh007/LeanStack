// Run only on a dedicated generator. Keep real hostnames in the server inventory.
import http from 'k6/http';
import exec from 'k6/execution';
import { check, randomSeed, sleep } from 'k6';
import { Counter, Rate, Trend } from 'k6/metrics';

const inventory = JSON.parse(open('./targets.json'));
const profile = __ENV.CONFIGURATION;
const sites = profile ? inventory.sites : [];
const target = profile ? 'fleet' : __ENV.STORE || 'origin';
const mode = __ENV.JOURNEY || 'verify';
const users = Number(__ENV.SHOPPERS || '1');
const routes = ['origin', 'uncached', 'cloudflare', 'gcore'];
const hostname = /^[a-z0-9-]+(\.[a-z0-9-]+)+$/;
const permalink = /^\/[a-z0-9_-]+(\/[a-z0-9_-]+)*\/$/;
const distribution = __ENV.DISTRIBUTION || 'uniform';
if (profile) {
    if (!/^[ABCD]$/.test(profile) || __ENV.STORE || inventory.configuration !== profile ||
        !['uniform', 'popular'].includes(distribution) ||
        !Array.isArray(sites) || !sites.length || sites.length > 51 || String(sites.length) !== __ENV.SITE_COUNT ||
        sites.some(s => !s || typeof s !== 'object') ||
        ['host', 'id', 'marker'].some(key => new Set(sites.map(s => s[key])).size !== sites.length) ||
        sites.some(s => typeof s.host !== 'string' || !hostname.test(s.host) ||
            typeof s.id !== 'string' || !/^[a-z][a-z0-9-]{0,31}$/.test(s.id) ||
            typeof s.marker !== 'string' || !s.marker.trim() || s.marker.length > 100 ||
            s.objectCache !== (profile === 'C' || profile === 'D') ||
            !Array.isArray(s.paths) || !s.paths.length || s.paths.some(p => typeof p !== 'string' || !permalink.test(p)) ||
            (s.product !== undefined && (!Number.isSafeInteger(s.product) || s.product < 1 ||
                typeof s.total !== 'string' || !/^\d+\.\d{2}$/.test(s.total) || !/^[A-Z]{3}$/.test(s.currency))) ||
            (s.weight !== undefined && (!Number.isInteger(s.weight) || s.weight < 1 || s.weight > 100)))) {
        throw new Error('Invalid benchmark inventory');
    }
} else if (!routes.includes(target) || !hostname.test(inventory[target] || '')) {
    throw new Error('Unknown store');
}
if (!['verify', 'browse', 'mixed', 'checkout'].includes(mode) ||
    ![1, 10, 20, 30, 40, 50, 100, 250, 500, 750, 1000].includes(users) || (mode === 'verify' && users !== 1)) {
    throw new Error('Select a supported journey and user count. Verification requires one user.');
}
const legacyProduct = __ENV.PRODUCT_ID || '';
const checkoutPath = __ENV.CHECKOUT_PATH || '/checkout/';
const productPath = __ENV.PRODUCT_PATH || '/shop/';
const writes = mode === 'mixed' || mode === 'checkout';
if (writes && (__ENV.TEST_ORDERS !== 'synthetic-bacs' ||
    (profile ? !sites.some(s => s.product) : !/^[1-9][0-9]*$/.test(legacyProduct)))) {
    throw new Error('Checkout requires a synthetic product and explicit offline-payment authorization');
}
for (const path of [checkoutPath, productPath]) {
    if (!permalink.test(path)) throw new Error('Expected a local permalink');
}

const tenants = profile ? sites : [{id: target, host: inventory[target], product: legacyProduct, paths: [productPath]}];
const slots = [];
for (const tenant of tenants) {
    for (let i = 0; i < (users === 1 ? 1 : tenant.weight || 1); i++) slots.push({tenant, offset: i});
}
let site;
let base;
let jar;
let phase;
function currentPhase() {
    if (phase === 'setup') return phase;
    const seconds = (Date.now() - exec.scenario.startTime) / 1000;
    if (users === 1) return 'probe';
    if (rate) return seconds < 300 ? 'hold' : 'drain';
    return seconds < (short ? 30 : 120) ? 'ramp' : seconds < (short ? 120 : 420) ? 'hold' : 'drain';
}
const ttfb = new Trend('step_ttfb', true);
const elapsed = new Trend('step_duration', true);
const orders = new Trend('checkout_journey', true);
const accepted = new Counter('orders_acknowledged');
const limited = new Counter('rate_limited');
const hits = new Rate('public_cache_hits');
const pageHits = { home: new Rate('home_cache_hits'), catalog: new Rate('catalog_cache_hits') };
const durations = {
    home: new Trend('home_duration', true),
    catalog: new Trend('catalog_duration', true),
    'add-to-cart': new Trend('add_to_cart_duration', true),
    cart: new Trend('cart_duration', true),
    'checkout-page': new Trend('checkout_page_duration', true),
    'submit-order': new Trend('checkout_duration', true),
};
const short = __ENV.WINDOW === 'short';
if (__ENV.WINDOW && (!short || mode !== 'mixed' || ![10, 20, 30, 40].includes(users))) {
    throw new Error('Short comparisons require mixed traffic and 10, 20, 30 or 40 users.');
}
const once = { executor: 'shared-iterations', vus: 1, iterations: tenants.length, maxDuration: profile ? '9m' : '90s' };
const ramp = {
    executor: 'ramping-vus', startVUs: 1,
    stages: short ? [
        { duration: '30s', target: users }, { duration: '90s', target: users }, { duration: '15s', target: 0 },
    ] : [{ duration: '2m', target: users }, { duration: '5m', target: users },
             { duration: '1m', target: 0 }],
    gracefulRampDown: '45s', gracefulStop: '45s',
};

const rate = Number(__ENV.VISITS_PER_MINUTE || 0);
if (__ENV.VISITS_PER_MINUTE && (!profile || short || users < 10 || !Number.isInteger(rate) || rate < 1 || rate > 6000)) {
    throw new Error('Invalid arrival rate');
}
const arrivals = { executor: 'constant-arrival-rate', rate, timeUnit: '1m', duration: '5m',
    preAllocatedVUs: users, maxVUs: users, gracefulStop: '45s' };
export const options = {
    scenarios: { shop: rate ? arrivals : users === 1 ? once : ramp },
    tags: { store: target, journey: mode, configuration: profile || 'legacy' },
    setupTimeout: profile ? '120s' : '60s',
    systemTags: ['status', 'method', 'name', 'scenario', 'expected_response'],
    summaryTrendStats: ['count', 'min', 'avg', 'med', 'p(90)', 'p(95)', 'p(99)', 'max'],
    maxRedirects: 0,
    discardResponseBodies: true,
    thresholds: {
        checks: [{ threshold: 'rate==1', abortOnFail: true }],
        http_req_failed: [{ threshold: 'rate==0', abortOnFail: true }],
        ...(rate ? { dropped_iterations: [{ threshold: 'count==0', abortOnFail: true }] } : {}),
    },
};

function visit(tenant) {
    site = tenant;
    base = 'https://' + site.host;
    jar = new http.CookieJar();
}

function request(name, path, isPublic, body = null) {
    const tags = { name, site: site.id, phase: currentPhase() };
    const params = { tags, jar, timeout: '20s', responseType: isPublic && !profile ? 'none' : 'text' };
    const gcore = target === 'gcore';
    const probe = gcore && !isPublic ? crypto.randomUUID() : '';
    if (probe) params.headers = { 'X-LeanStack-Probe': probe };
    const r = body ? http.post(base + path, body, params) : http.get(base + path, params);
    if (r.status === 429) limited.add(1);
    if (!check(r, { 'HTTP 200': response => response.status === 200 })) {
        exec.test.abort('HTTP failure in ' + name + ' (' + r.status + ')');
    }
    const origin = r.headers['X-Microcache'] || '';
    const edge = gcore ? r.headers.Cache : r.headers['Cf-Cache-Status'];
    const cdn = target === 'cloudflare' || gcore || profile === 'D';
    const hit = /^HIT\b/i;
    if (profile) {
        if (!cdn && (edge || r.headers['Cf-Ray'] || r.headers.Cache || r.headers['X-Cache'] || Number(r.headers.Age || 0) !== 0)) {
            exec.test.abort('Unexpected edge');
        }
        if (cdn && (!r.headers['Cf-Ray'] || !edge)) exec.test.abort('Expected Cloudflare');
        if (cdn && (r.headers.Cache || r.headers['X-Cache'])) exec.test.abort('Unexpected edge');
        if (isPublic && (!r.body.includes(site.marker) ||
            tenants.some(other => other !== site && r.body.includes(other.marker)))) exec.test.abort('Wrong tenant');
        if (isPublic && (r.headers['Set-Cookie'] || Object.keys(r.cookies).length)) exec.test.abort('Public session cookie');
        if (isPublic && (profile === 'A' ? origin !== 'BYPASS' : !/^(HIT|MISS|EXPIRED)$/.test(origin))) {
            exec.test.abort('Unexpected origin cache');
        }
        if (isPublic && cdn && !/^(HIT|MISS|EXPIRED|REVALIDATED)$/.test(edge)) exec.test.abort('Unexpected edge cache');
    }
    if (isPublic) {
        const status = cdn ? edge : origin;
        if (!status) exec.test.abort('Missing expected cache header for ' + target);
        if (target === 'uncached' && origin !== 'BYPASS') exec.test.abort('Page cache was not bypassed');
        if (name.endsWith('-warm') && !hit.test(status)) exec.test.abort('Expected a warm public cache');
        if (pageHits[name]) {
            hits.add(hit.test(status), tags);
            pageHits[name].add(hit.test(status), tags);
        }
    } else {
        // Angie omits upstream cache status for POST outside its cacheable methods.
        const policy = (r.headers['Cache-Control'] || '').toLowerCase().split(',').map(s => s.trim());
        const shared = policy.includes('public') || policy.some(s => /^(s-maxage|max-age)\s*=\s*"?[1-9]/.test(s));
        const noStore = policy.includes('no-store') && policy.includes('private') && !shared;
        const submit = name === 'submit-order' && body !== null;
        const protectedRead = !submit && !shared && (policy.includes('no-store') ||
            (policy.includes('private') && policy.includes('no-cache') && policy.includes('max-age=0')));
        const privatePost = submit && !origin && noStore;
        // Gcore reports MISS on private reads and omits Cache on POST. Prove a fresh origin round trip.
        const safeEdge = gcore ? noStore && r.headers['X-Id'] && r.headers['X-Leanstack-Proof'] === probe &&
            (edge === 'MISS' || edge === 'BYPASS' || (submit && edge === undefined)) :
            (!cdn && !edge) || /^(BYPASS|DYNAMIC)$/i.test(edge || '');
        if ((origin !== 'BYPASS' && !privatePost) || !safeEdge || (profile && !noStore && !protectedRead) ||
            Number(r.headers.Age || 0) !== 0 ||
            (r.headers['X-Cache'] && !/^(BYPASS|DYNAMIC)$/i.test(r.headers['X-Cache']))) {
            exec.test.abort('Private response cache safety check failed in ' + name);
        }
    }
    // Exclude setup probes from every page timing.
    if (durations[name]) durations[name].add(r.timings.duration, tags);
    if (phase !== 'setup') {
        ttfb.add(r.timings.waiting, tags);
        elapsed.add(r.timings.duration, tags);
    }
    return r;
}

export function setup() {
    if (__ENV.RUN_APPROVED !== 'yes') exec.test.abort('Run is inactive');
    phase = 'setup';
    for (const tenant of tenants) {
        visit(tenant);
        request('home-preflight', '/', true);
        if (target !== 'uncached' && profile !== 'A') request('home-warm', '/', true);
        if (profile && !site.product) continue;
        const cart = request('empty-cart', '/?rest_route=/wc/store/v1/cart', false).json();
        if (!cart.totals || cart.items_count !== 0) exec.test.abort('Expected an empty private WooCommerce cart');
    }
}

export default function () {
    const index = exec.scenario.iterationInTest;
    const slot = slots[index % slots.length];
    visit(slot.tenant);
    const round = Math.floor(index / slots.length) * (users === 1 ? 1 : site.weight || 1) + slot.offset;
    phase = undefined;
    if (profile) randomSeed(20261220 + index);
    const product = String(site.product);
    request('home', '/', true);
    sleep(2 + Math.random() * 4);
    let pageIndex = round % site.paths.length;
    if (distribution === 'popular' && site.paths.length >= 5) {
        const hot = Math.floor(site.paths.length / 5);
        pageIndex = round % 5 < 4 ? (round - Math.floor(round / 5)) % hot :
            hot + Math.floor(round / 5) % (site.paths.length - hot);
    }
    request('catalog', site.paths[pageIndex], true);
    if (!writes || !site.product) return;
    const segment = round % 10;
    if (mode === 'mixed' && segment >= 2) return;
    sleep(2 + Math.random() * 4);
    request('add-to-cart', '/?add-to-cart=' + product, false);
    const cart = request('cart', '/?rest_route=/wc/store/v1/cart', false).json();
    if (cart.items_count !== 1 || String(cart.items[0].id) !== product || cart.items[0].quantity !== 1) {
        exec.test.abort('Cart did not contain exactly one fixture item');
    }
    if (mode === 'mixed' && segment === 1) return;
    const started = Date.now();
    const page = request('checkout-page', checkoutPath, false).html();
    const nonce = page.find('input[name="woocommerce-process-checkout-nonce"]').attr('value');
    if (!nonce || !page.find('input[value="bacs"]').size()) exec.test.abort('Classic test checkout is unavailable');
    sleep(2 + Math.random() * 4);
    const result = request('submit-order', '/?wc-ajax=checkout', false, {
        'woocommerce-process-checkout-nonce': nonce, billing_first_name: 'Test', billing_last_name: 'Shopper',
        billing_country: 'US', billing_address_1: '1 Fixture Road', billing_city: 'Sacramento',
        billing_state: 'CA', billing_postcode: '95814', billing_phone: '2025550100',
        billing_email: 'shopper-' + exec.scenario.iterationInTest + '@example.test',
        payment_method: 'bacs', terms: 'on', 'terms-field': '1',
    });
    const order = result.json();
    const match = /(?:\/order-received\/|[?&]order-received=)([1-9][0-9]*)(?:[/?&]|$)/.exec(order.redirect || '');
    if (order.result !== 'success' || !match || /[\\\s#]/.test(order.redirect) ||
        !(order.redirect.startsWith(base + '/') || /^\/[^/]/.test(order.redirect))) {
        exec.test.abort('Order acknowledgement missing. Reconcile before retry.');
    }
    accepted.add(1, {site: site.id, phase: currentPhase()});
    // Retain only the numeric fixture ID for private database reconciliation.
    console.log('ack ' + site.id + ' ' + match[1]);
    if (profile) {
        const confirmation = order.redirect.startsWith('/') ? order.redirect : order.redirect.slice(base.length);
        if (!/^\/[a-z0-9/_-]+\/order-received\/\d+\/\?key=[a-zA-Z0-9_-]+$/.test(confirmation)) {
            exec.test.abort('Unexpected confirmation route');
        }
        const receipt = request('confirmation', confirmation, false);
        if (!receipt.body.includes(match[1])) exec.test.abort('Order number missing from confirmation');
        orders.add(Date.now() - started, {site: site.id, phase: currentPhase()});
    }
}
