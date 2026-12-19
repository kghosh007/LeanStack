// Run only on a dedicated generator. Keep real hostnames in the server inventory.
import http from 'k6/http';
import exec from 'k6/execution';
import { check, sleep } from 'k6';
import { Counter, Rate, Trend } from 'k6/metrics';

const inventory = JSON.parse(open('./targets.json'));
const target = __ENV.STORE || 'origin';
const mode = __ENV.JOURNEY || 'verify';
const users = Number(__ENV.SHOPPERS || '1');
const routes = ['origin', 'uncached', 'cloudflare', 'gcore'];
const host = inventory[target];
if (!routes.includes(target) || !/^[a-z0-9-]+(\.[a-z0-9-]+)+$/.test(host || '')) {
    throw new Error('Unknown store');
}
if (!['verify', 'browse', 'mixed', 'checkout'].includes(mode) ||
    ![1, 10, 20, 30, 40, 50, 100, 250, 500, 750, 1000].includes(users) || (mode === 'verify' && users !== 1)) {
    throw new Error('Select a supported journey and user count. Verification requires one user.');
}
const product = __ENV.PRODUCT_ID || '';
const checkoutPath = __ENV.CHECKOUT_PATH || '/checkout/';
const productPath = __ENV.PRODUCT_PATH || '/shop/';
const writes = mode === 'mixed' || mode === 'checkout';
if (writes && (__ENV.TEST_ORDERS !== 'synthetic-bacs' || !/^[1-9][0-9]*$/.test(product))) {
    throw new Error('Checkout requires a synthetic product and explicit offline-payment authorization');
}
for (const path of [checkoutPath, productPath]) {
    if (!/^\/[a-z0-9_-]+(\/[a-z0-9_-]+)*\/$/.test(path)) throw new Error('Expected a local permalink');
}

const base = 'https://' + host;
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
const once = { executor: 'shared-iterations', vus: 1, iterations: 1, maxDuration: '90s' };
const ramp = {
    executor: 'ramping-vus', startVUs: 1,
    stages: short ? [
        { duration: '30s', target: users }, { duration: '90s', target: users }, { duration: '15s', target: 0 },
    ] : [{ duration: '2m', target: users }, { duration: '5m', target: users },
             { duration: '1m', target: 0 }],
    gracefulRampDown: '45s', gracefulStop: '45s',
};

export const options = {
    scenarios: { shop: users === 1 ? once : ramp },
    tags: { store: target, journey: mode },
    systemTags: ['status', 'method', 'name', 'scenario', 'expected_response'],
    summaryTrendStats: ['count', 'min', 'avg', 'med', 'p(90)', 'p(95)', 'p(99)', 'max'],
    maxRedirects: 0,
    discardResponseBodies: true,
    thresholds: {
        checks: [{ threshold: 'rate==1', abortOnFail: true }],
        http_req_failed: [{ threshold: 'rate==0', abortOnFail: true }],
    },
};

function request(name, path, isPublic, body = null) {
    const params = { tags: { name }, timeout: '20s', responseType: isPublic ? 'none' : 'text' };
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
    const cdn = target === 'cloudflare' || gcore;
    const hit = /^HIT\b/i;
    if (isPublic) {
        const status = cdn ? edge : origin;
        if (!status) exec.test.abort('Missing expected cache header for ' + target);
        if (target === 'uncached' && origin !== 'BYPASS') exec.test.abort('Page cache was not bypassed');
        if (name === 'home-warm' && !hit.test(status)) exec.test.abort('Expected a warm public cache');
        if (pageHits[name]) {
            hits.add(hit.test(status));
            pageHits[name].add(hit.test(status));
        }
    } else {
        // Angie omits upstream cache status for POST outside its cacheable methods.
        const policy = (r.headers['Cache-Control'] || '').toLowerCase().split(',').map(s => s.trim());
        const noStore = policy.includes('no-store') && policy.includes('private') && !policy.includes('public');
        const submit = name === 'submit-order' && body !== null;
        const privatePost = submit && !origin && noStore;
        // Gcore reports MISS on private reads and omits Cache on POST. Prove a fresh origin round trip.
        const safeEdge = gcore ? noStore && r.headers['X-Id'] && r.headers['X-Leanstack-Proof'] === probe &&
            (edge === 'MISS' || edge === 'BYPASS' || (submit && edge === undefined)) :
            (!cdn && !edge) || /^(BYPASS|DYNAMIC)$/i.test(edge || '');
        if ((origin !== 'BYPASS' && !privatePost) || !safeEdge || Number(r.headers.Age || 0) !== 0 ||
            (r.headers['X-Cache'] && !/^(BYPASS|DYNAMIC)$/i.test(r.headers['X-Cache']))) {
            exec.test.abort('Private response cache safety check failed in ' + name);
        }
    }
    // Exclude setup probes from every page timing.
    if (durations[name]) durations[name].add(r.timings.duration);
    return r;
}

export function setup() {
    if (__ENV.RUN_APPROVED !== 'yes') exec.test.abort('Run is inactive');
    request('home-preflight', '/', true);
    if (target !== 'uncached') request('home-warm', '/', true);
    const cart = request('empty-cart', '/?rest_route=/wc/store/v1/cart', false).json();
    if (!cart.totals || cart.items_count !== 0) exec.test.abort('Expected an empty private WooCommerce cart');
}

export default function () {
    request('home', '/', true);
    sleep(2 + Math.random() * 4);
    request('catalog', productPath, true);
    if (!writes) return;
    const segment = exec.scenario.iterationInTest % 10;
    if (mode === 'mixed' && segment >= 2) return;
    sleep(2 + Math.random() * 4);
    request('add-to-cart', '/?add-to-cart=' + product, false);
    const cart = request('cart', '/?rest_route=/wc/store/v1/cart', false).json();
    if (cart.items_count !== 1 || String(cart.items[0].id) !== product || cart.items[0].quantity !== 1) {
        exec.test.abort('Cart did not contain exactly one fixture item');
    }
    if (mode === 'mixed' && segment === 1) return;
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
    if (order.result !== 'success' || !match ||
        !(order.redirect.startsWith(base + '/') || /^\/[^/]/.test(order.redirect))) {
        exec.test.abort('Order acknowledgement missing. Reconcile before retry.');
    }
    accepted.add(1);
    // Retain only the numeric fixture ID for private database reconciliation.
    console.log('ack ' + target + ' ' + match[1]);
}
