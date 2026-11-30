"""#179: actual built person-pilot page, browser fetch stub, no HTTP/storage proof."""
import hashlib
import json
import os
import subprocess
import sys
import threading
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit
from playwright.sync_api import sync_playwright, expect

expect.set_options(timeout=2500)

SITE = Path(sys.argv[1]).resolve()
OUT = Path(sys.argv[2])
ENGINE = os.environ.get('BROWSER_ENGINE', 'chromium')
FLOWS = (
    ('employee_sick', 'employee_sick', 'sickPay', 'v52', 'employee-sick-guidance.js', False),
    ('unemployed_sick', 'unemployed_sick', 'program', 'v49', 'unemployed-sick-guidance.js', False),
    ('work_context', 'employee_sick&work_context=invoiced_worker', None, 'v64', 'employee-sick-work-context-extension.js', True),
)
KEYS = ('learned_new', 'useful', 'next_step_clear')
MESSAGES = {
    'sv': ('Feedbacken kunde inte skickas just nu.', 'Tack! Endast strukturerad produktfeedback skickades.', 'Tack! Feedbacken är sparad.'),
    'ar': ('تعذر إرسال الملاحظات الآن.', 'شكراً! أرسلنا فقط ملاحظات منتج منظمة.', 'شكراً! تم حفظ الملاحظات.'),
    'fa': ('ارسال بازخورد اکنون ممکن نیست.', 'سپاس! فقط بازخورد ساختاریافته محصول ارسال شد.', 'ممنون! بازخورد ذخیره شد.'),
}
STUB = """(() => {
  const original = window.fetch.bind(window);
  window.feedbackAudit = {mode:'ok', calls:[], pending:[]};
  window.fetch = (url, options) => {
    const a = window.feedbackAudit;
    // Delay only the real local capability-profile response, not its contents.
    // Release it after the focused module has mounted to exercise late legacy render.
    if (new URL(url, location.href).pathname.endsWith('/config/public_pilot_capabilities.json')) {
      const response = original(url, options);
      return new Promise((resolve, reject) => {
        a.releaseProfile = () => response.then(resolve, reject);
      });
    }
    if (!String(url).endsWith('/functions/v1/pilot-feedback')) return original(url, options);
    a.calls.push({method:options.method, payload:JSON.parse(options.body)});
    if (a.mode === 'pending') return new Promise((resolve, reject) => {
      a.pending.push(resolve);
      options.signal?.addEventListener('abort', () => reject(new DOMException('Aborted', 'AbortError')), {once:true});
    });
    if (a.mode === 'reject') return Promise.reject(new Error('synthetic offline failure'));
    return Promise.resolve({ok:a.mode === 'ok', status:a.mode === 'ok' ? 200 : 503});
  };
})();"""

class SetupError(Exception):
    pass

class Quiet(SimpleHTTPRequestHandler):
    def log_message(self, *args):
        pass

def require(ok, reason):
    if not ok:
        raise AssertionError(reason)

def run_case(page, base, row, lang, case):
    name, focus, question, version, filename, extension = row
    send = page.locator('[data-send-work-context-feedback]' if extension else '[data-send-feedback]')
    status = page.locator('[data-work-context-feedback-status]' if extension else '[data-feedback-status]')
    error, sent, extended_sent = MESSAGES[lang]
    if extension:
        sent = extended_sent
        if lang == 'fa':
            error = 'فعلاً ارسال بازخورد ممکن نیست.'
    def start():
        actor = 'employee' if name == 'employee_sick' else 'private_person'
        value = 'yes' if case == 'stale_panel' else 'unsure'
        entry = page.locator(f'input[name="{question}"][value="{value}"]') if question else send
        try:
            page.goto(f'{base}/person-pilot.html?actor_type={actor}&focus={focus}&lang={lang}', wait_until='load')
            expect(entry).to_be_visible()
            gate = page.evaluate("""async () => {
                const a = window.feedbackAudit, w = window.StodPublicPilotWiringState;
                if (typeof a.releaseProfile !== 'function' || !w?.wired || !w.started) {
                    throw new Error('real local capability load was not captured');
                }
                a.releaseProfile();
                return await Promise.race([w.started, new Promise((_, reject) =>
                    setTimeout(() => reject(new Error('capability load timed out')), 4000))]);
            }""")
            require(gate.get('ready') and gate.get('valid'), 'real local capability profile not ready/valid')
        except Exception as exc:
            raise SetupError(str(exc)) from exc
        # The focused entry was observed before the real gate settled. Losing it
        # now is a product assertion, not a setup failure or a missing locator.
        require(entry.count() == 1 and entry.is_visible(), 'focused entry erased by late capability load')
        if question:
            entry.click()
        expect(send).to_be_visible()
        require(page.locator('html').get_attribute('lang') == lang, 'language not selected')
        require(page.locator('html').get_attribute('dir') == ('ltr' if lang == 'sv' else 'rtl'), 'direction not selected')
    def answer(values):
        for key, value in zip(KEYS, values):
            page.locator(f'input[name="{key}"][value="{value}"]').check()
    def calls():
        return page.evaluate('feedbackAudit.calls')
    def mode(value):
        page.evaluate('(v) => {feedbackAudit.mode=v}', value)
    def expected(values):
        # The actual full-page transport is wrapped by person-context-learning.js.
        # Assert exact allowlisted actor + route tokens for the canonical handoffs,
        # not just the unprefixed local handler value.
        transport_flow = {'employee_sick':'employee_employee_sick',
                          'unemployed_sick':'private_person_unemployed_sick',
                          'work_context':'private_person_employee_sick'}[name]
        return {'method':'POST', 'payload':{'app_version':version, 'language':lang,
                'flow':transport_flow,
                **dict(zip(KEYS, [v == 'yes' for v in values])), 'ratings':{}}}
    def one(values):
        require(calls() == [expected(values)], 'not exactly one minimal explicit-boolean payload')
    start()
    mixed = ('no', 'yes', 'no')
    if case == 'empty':
        send.click()
        require(calls() == [], 'empty POST')
    elif case == 'partial':
        answer(('no',))
        send.click()
        require(calls() == [], 'partial POST')
    elif case == 'all_false':
        values = ('no', 'no', 'no')
        answer(values); send.click(); one(values)
        expect(status).to_have_text(sent)
    elif case == 'pending':
        answer(mixed); mode('pending')
        send.evaluate('(b) => {b.click(); b.click()}')
        one(mixed)
        expect(send).to_be_disabled()
        for key in KEYS:
            for radio in page.locator(f'input[name="{key}"]').all():
                expect(radio).to_be_disabled()
        expect(status).not_to_have_text(sent)
        page.evaluate('feedbackAudit.pending[0]({ok:true,status:200})')
        expect(status).to_have_text(sent)
        expect(send).to_be_disabled()
    elif case == 'terminal':
        answer(mixed); send.click(); one(mixed)
        expect(status).to_have_text(sent)
        send.evaluate('(b) => b.click()'); one(mixed)
        expect(send).to_be_disabled()
    elif case in ('http_error_retry', 'rejection_retry'):
        answer(mixed); mode('error' if case == 'http_error_retry' else 'reject')
        send.click(); one(mixed)
        expect(status).to_have_text(error)
        expect(send).to_be_enabled()
        for key, value in zip(KEYS, mixed):
            expect(page.locator(f'input[name="{key}"][value="{value}"]')).to_be_checked()
        mode('ok'); send.click()
        expect(status).to_have_text(sent)
        require(calls() == [expected(mixed), expected(mixed)], 'retry lost answers or duplicated POST')
    elif case == 'timeout_retry':
        answer(mixed); mode('pending')
        # Control browser time only after the actual focused page and profile settle.
        page.clock.install()
        send.click(); one(mixed)
        expect(send).to_be_disabled()
        expect(status).not_to_have_text(sent)
        page.clock.fast_forward(10001)
        expect(status).to_have_text(error)
        expect(send).to_be_enabled()
        for key, value in zip(KEYS, mixed):
            expect(page.locator(f'input[name="{key}"][value="{value}"]')).to_be_checked()
        mode('ok'); send.click()
        expect(status).to_have_text(sent)
        require(calls() == [expected(mixed), expected(mixed)], 'timeout retry lost answers or duplicated POST')
        expect(send).to_be_disabled()
    elif case == 'reset':
        answer(mixed); send.click(); one(mixed)
        expect(status).to_have_text(sent)
        start()
        expect(status).to_be_empty(); expect(send).to_be_enabled()
        for key in KEYS:
            require(page.locator(f'input[name="{key}"]:checked').count() == 0, 'reset retained answer')
        send.click(); require(calls() == [], 'reset sent unanswered POST')
    elif case == 'stale_panel':
        # The existing unemployed programme flow replaces its feedback panel in-place.
        answer(mixed); mode('pending'); send.click(); one(mixed)
        page.locator('[data-long-program-check]').click()
        page.locator('input[name="longProgramSick"][value="unsure"]').click()
        expect(send).to_be_visible(); expect(send).to_be_enabled()
        expect(status).to_be_empty()
        page.evaluate('feedbackAudit.pending[0]({ok:true,status:200})')
        expect(status).to_be_empty()
        for key in KEYS:
            require(page.locator(f'input[name="{key}"]:checked').count() == 0, 'replacement retained answers')
        mode('ok'); answer(mixed); send.click()
        expect(status).to_have_text(sent)
        require(calls() == [expected(mixed), expected(mixed)], 'replacement cannot submit its own answers')
    else:
        raise AssertionError('unknown scenario')

CASES = ('empty', 'partial', 'all_false', 'pending', 'terminal', 'http_error_retry', 'rejection_retry', 'timeout_retry', 'reset')
server = ThreadingHTTPServer(('127.0.0.1', 0), lambda *a, **kw: Quiet(*a, directory=str(SITE), **kw))
threading.Thread(target=server.serve_forever, daemon=True).start()
base = f'http://127.0.0.1:{server.server_port}'
results = []
try:
    with sync_playwright() as p:
        browser = getattr(p, ENGINE).launch(headless=True)
        browser_version = browser.version
        for row in FLOWS:
            for lang in ('sv', 'ar', 'fa'):
                for case in CASES + (('stale_panel',) if row[0] == 'unemployed_sick' else ()):
                    ctx = browser.new_context(viewport={'width':390,'height':900}, service_workers='block')
                    ctx.add_init_script(STUB)
                    ctx.route('**/*', lambda route: route.continue_() if urlsplit(route.request.url).netloc == urlsplit(base).netloc else route.abort())
                    page = ctx.new_page(); page.set_default_timeout(2500)
                    errors = []
                    page.on('pageerror', lambda exc: errors.append(str(exc)))
                    result = {'flow':row[0], 'language':lang, 'case':case}
                    try:
                        run_case(page, base, row, lang, case)
                        require(not errors, 'uncaught JS error: ' + str(errors))
                        result['status'] = 'PASS'
                    except SetupError as exc:
                        result.update(status='SETUP_ERROR', detail=str(exc)[:1000])
                    except Exception as exc:
                        result.update(status='FAIL', detail=str(exc)[:1000])
                    finally:
                        try:
                            result['captured_calls'] = page.evaluate('window.feedbackAudit?.calls || []')
                        except Exception:
                            result['captured_calls'] = None
                        result['page_errors'] = errors
                        if result['status'] != 'PASS':
                            try:
                                result['route_state'] = page.evaluate("""() => ({
                                    path: location.pathname, query: location.search,
                                    headings: [...document.querySelectorAll('#main h1, #main h2')].map(e => e.textContent),
                                    gate: window.StodPublicPilotWiringState?.runtime?.getStatus(),
                                    focusedInputs: [...document.querySelectorAll('#main input')].map(e => e.name)
                                })""")
                            except Exception:
                                result['route_state'] = None
                        ctx.close(); results.append(result)
        browser.close()
finally:
    server.shutdown(); server.server_close()
report = {'scope':'built full page, real browser, controlled fetch; no real HTTP/storage or physical device',
          'head_sha':os.environ.get('PR_HEAD'), 'base_sha':os.environ.get('PR_BASE'),
          'tested_checkout_sha':subprocess.check_output(['git','rev-parse','HEAD'], text=True).strip(),
          'engine':ENGINE, 'browser_version':browser_version,
          'built_sha256':{row[4]:hashlib.sha256((SITE/'client'/row[4]).read_bytes()).hexdigest() for row in FLOWS},
          'expected':len(FLOWS)*3*len(CASES)+3, 'executed':len(results),
          'setup_errors':sum(r['status']=='SETUP_ERROR' for r in results),
          'passed':sum(r['status']=='PASS' for r in results), 'results':results}
OUT.write_text(json.dumps(report, ensure_ascii=False, indent=2)+'\n')
print(json.dumps(report, ensure_ascii=False, indent=2))
sys.exit(0 if report['passed']==report['expected'] else 1)
