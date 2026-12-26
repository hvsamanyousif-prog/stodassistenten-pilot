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


PENSION_ROW = ('pension_housing', 'pension_housing', None, '0.5.0', 'pension-housing.js', False)
PENSION_CASES = ('late_profile', 'empty', 'partial', 'all_false', 'pending', 'terminal',
                 'http_error_retry', 'rejection_retry', 'timeout_retry', 'reset')
PENSION_MESSAGES = {
    'sv': ('Feedbacken kunde inte skickas just nu.', 'Tack! Endast strukturerad produktfeedback skickades.'),
    'ar': ('تعذر إرسال الملاحظات الآن.', 'شكراً! أُرسلت ملاحظات منتج منظمة فقط.'),
    'fa': ('فعلاً ارسال بازخورد ممکن نیست.', 'ممنون! فقط بازخورد ساختاری محصول ارسال شد.'),
}

def run_pension_case(page, base, lang, case):
    send = page.locator('#pensionFbSend')
    status = page.locator('#pensionFbStatus')
    choices = page.locator('#main [data-fb]')
    error, sent = PENSION_MESSAGES[lang]
    mixed = ('no', 'yes', 'no')

    def start(direct=False):
        url = f'{base}/person-pilot.html?actor_type=private_person&lang={lang}'
        if direct:
            url += '&focus=pension_housing'
        entry = page.locator('[data-answer="age:yes"]') if direct else page.locator('button.demo[onclick*="pension"]')
        try:
            page.goto(url, wait_until='load')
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
        # The real focused entry was visible before the delayed profile settled.
        require(entry.count() == 1 and entry.is_visible(), 'pension entry erased by late capability load')
        if not direct:
            entry.click()
            page.locator('#pensionHousingChoice').click()
        # Exercise the alternate verification result as well as calculator result.
        if case == 'all_false':
            page.locator('[data-answer="age:no"]').click()
        else:
            for key in ('age', 'fullPension', 'residence'):
                page.locator(f'[data-answer="{key}:yes"]').click()
        expect(send).to_be_visible()
        require(page.locator('html').get_attribute('lang') == lang, 'language not selected')
        require(page.locator('html').get_attribute('dir') == ('ltr' if lang == 'sv' else 'rtl'), 'direction not selected')

    def answer(values):
        for key, value in zip(KEYS, values):
            page.locator(f'[data-fb="{key}:{value}"]').click()

    def calls():
        return page.evaluate('feedbackAudit.calls')

    def mode(value):
        page.evaluate('(v) => {feedbackAudit.mode=v}', value)

    def expected(values):
        return {'method':'POST', 'payload':{'app_version':'0.5.0', 'language':lang,
                'flow':'private_person_pension_housing',
                **dict(zip(KEYS, [v == 'yes' for v in values])), 'ratings':{}}}

    def one(values):
        require(calls() == [expected(values)], 'not exactly one minimal explicit-boolean pension payload')

    def retained(values):
        for key, value in zip(KEYS, values):
            expect(page.locator(f'[data-fb="{key}:{value}"]')).to_have_class('fb selected')

    start(direct=case == 'late_profile')
    if case == 'late_profile':
        require(calls() == [], 'unsolicited POST after direct focused entry')
    elif case == 'empty':
        send.click()
        require(calls() == [], 'empty POST')
    elif case == 'partial':
        answer(('no',)); send.click()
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
        for button in choices.all():
            expect(button).to_be_disabled()
        expect(status).not_to_have_text(sent)
        page.evaluate('feedbackAudit.pending[0]({ok:true,status:200})')
        expect(status).to_have_text(sent)
        expect(send).to_be_disabled()
    elif case == 'terminal':
        answer(mixed); send.click(); one(mixed)
        expect(status).to_have_text(sent)
        send.evaluate('(b) => b.click()'); one(mixed)
        expect(send).to_be_disabled()
    elif case in ('http_error_retry', 'rejection_retry', 'timeout_retry'):
        answer(mixed)
        mode({'http_error_retry':'error', 'rejection_retry':'reject', 'timeout_retry':'pending'}[case])
        if case == 'timeout_retry':
            page.clock.install()
        send.click(); one(mixed)
        if case == 'timeout_retry':
            expect(status).not_to_have_text(sent)
            page.clock.fast_forward(10001)
        expect(status).to_have_text(error)
        expect(send).to_be_enabled()
        retained(mixed)
        for button in choices.all():
            expect(button).to_be_enabled()
        mode('ok'); send.click()
        expect(status).to_have_text(sent)
        require(calls() == [expected(mixed), expected(mixed)], 'retry lost answers or duplicated POST')
        expect(send).to_be_disabled()
    elif case == 'reset':
        answer(mixed); send.click(); one(mixed)
        expect(status).to_have_text(sent)
        start()
        expect(status).to_be_empty(); expect(send).to_be_enabled()
        require(page.locator('#main [data-fb].selected').count() == 0, 'reset retained answer')
        send.click(); require(calls() == [], 'reset sent unanswered POST')
    else:
        raise AssertionError('unknown pension scenario')


DISABILITY_ROW = ('disability_home_support', 'disability_home_support', None, '0.5.5', 'disability-home-support-guidance.js', False)
DISABILITY_CASES = ('late_profile', 'empty', 'partial', 'all_false', 'pending', 'terminal',
                    'http_error_retry', 'rejection_retry', 'timeout_retry', 'reset')
DISABILITY_MESSAGES = {
    'sv': ('Feedbacken kunde inte skickas just nu.', 'Tack! Endast strukturerad produktfeedback skickades.'),
    'ar': ('تعذر إرسال الملاحظات الآن.', 'شكراً! أُرسلت فقط ملاحظات منتج منظمة.'),
    'fa': ('ارسال بازخورد اکنون ممکن نیست.', 'سپاس! فقط بازخورد ساختاریافته محصول ارسال شد.'),
}

def run_disability_case(page, base, lang, case):
    send = page.locator('#main .btn.primary')
    status = page.locator('#main .status')
    choices = page.locator('#main .fbs .fb')
    error, sent = DISABILITY_MESSAGES[lang]
    mixed = ('no', 'yes', 'no')

    def start():
        # Direct handoff exercises the existing route; the late-profile scenario
        # also exercises the existing question/choice path.
        url = f'{base}/person-pilot.html?actor_type=private_person&focus=disability_home_support&lang={lang}'
        choose = case == 'late_profile'
        if not choose:
            url += '&support_need=structure'
        entry = page.locator('#main button.choice').first if choose else send
        try:
            page.goto(url, wait_until='load')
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
        require(entry.count() == 1 and entry.is_visible(), 'disability entry erased by late capability load')
        if choose:
            entry.click()
        expect(send).to_be_visible()
        require(choices.count() == 6, 'expected three explicit binary questions')
        require(page.locator('html').get_attribute('lang') == lang, 'language not selected')
        require(page.locator('html').get_attribute('dir') == ('ltr' if lang == 'sv' else 'rtl'), 'direction not selected')

    def answer(values):
        for i, value in enumerate(values):
            choices.nth(i * 2 + (0 if value == 'yes' else 1)).click()

    def calls():
        return page.evaluate('feedbackAudit.calls')

    def mode(value):
        page.evaluate('(v) => {feedbackAudit.mode=v}', value)

    def expected(values):
        return {'method':'POST', 'payload':{'app_version':'0.5.5', 'language':lang,
                'flow':'private_person_disability_home_support',
                **dict(zip(KEYS, [v == 'yes' for v in values])), 'ratings':{}}}

    def one(values):
        require(calls() == [expected(values)], 'not exactly one minimal explicit-boolean disability payload')

    def retained(values):
        for i, value in enumerate(values):
            expect(choices.nth(i * 2 + (0 if value == 'yes' else 1))).to_have_attribute('aria-pressed', 'true')

    start()
    if case == 'late_profile':
        require(calls() == [], 'unsolicited POST after focused entry')
    elif case == 'empty':
        send.click(); require(calls() == [], 'empty POST')
    elif case == 'partial':
        answer(('no',)); send.click(); require(calls() == [], 'partial POST')
    elif case == 'all_false':
        values = ('no', 'no', 'no')
        answer(values); send.click(); one(values)
        expect(status).to_have_text(sent)
    elif case == 'pending':
        answer(mixed); mode('pending')
        send.evaluate('(b) => {b.click(); b.click()}'); one(mixed)
        expect(send).to_be_disabled()
        for button in choices.all():
            expect(button).to_be_disabled()
        expect(status).not_to_have_text(sent)
        page.evaluate('feedbackAudit.pending[0]({ok:true,status:200})')
        expect(status).to_have_text(sent); expect(send).to_be_disabled()
    elif case == 'terminal':
        answer(mixed); send.click(); one(mixed)
        expect(status).to_have_text(sent)
        send.evaluate('(b) => b.click()'); one(mixed)
        expect(send).to_be_disabled()
    elif case in ('http_error_retry', 'rejection_retry', 'timeout_retry'):
        answer(mixed)
        mode({'http_error_retry':'error', 'rejection_retry':'reject', 'timeout_retry':'pending'}[case])
        if case == 'timeout_retry':
            page.clock.install()
        send.click(); one(mixed)
        if case == 'timeout_retry':
            expect(status).not_to_have_text(sent)
            page.clock.fast_forward(10001)
        expect(status).to_have_text(error); expect(send).to_be_enabled()
        retained(mixed)
        for button in choices.all():
            expect(button).to_be_enabled()
        mode('ok'); send.click(); expect(status).to_have_text(sent)
        require(calls() == [expected(mixed), expected(mixed)], 'retry lost answers or duplicated POST')
        expect(send).to_be_disabled()
    elif case == 'reset':
        answer(mixed); send.click(); one(mixed)
        expect(status).to_have_text(sent)
        start()
        expect(status).to_be_empty(); expect(send).to_be_enabled()
        require(page.locator('#main .fb[aria-pressed="true"]').count() == 0, 'reset retained answer')
        send.click(); require(calls() == [], 'reset sent unanswered POST')
    else:
        raise AssertionError('unknown disability scenario')


ADULT_COST_ROW = ('adult_extra_costs', 'adult_extra_costs', None, '0.5.0', 'adult-extra-costs-guidance.js', False)
ADULT_COST_CASES = ('late_profile', 'empty', 'partial', 'all_false', 'pending', 'terminal',
                    'http_error_retry', 'rejection_retry', 'timeout_retry', 'reset')
ADULT_COST_MESSAGES = {
    'sv': ('Feedbacken kunde inte skickas just nu.', 'Tack! Endast strukturerad produktfeedback skickades.'),
    'ar': ('تعذر إرسال الملاحظات الآن.', 'شكراً! أرسلنا فقط ملاحظات منتج منظمة.'),
    'fa': ('ارسال بازخورد اکنون ممکن نیست.', 'سپاس! فقط بازخورد ساختاریافته محصول ارسال شد.'),
}

def run_adult_cost_case(page, base, lang, case):
    send = page.locator('#main .btn.primary')
    status = page.locator('#main .status')
    choices = page.locator('#main .fbs .fb')
    error, sent = ADULT_COST_MESSAGES[lang]
    mixed = ('no', 'yes', 'no')

    def start():
        url = f'{base}/person-pilot.html?actor_type=private_person&focus=adult_extra_costs&lang={lang}'
        entry = page.locator('#main button.choice')
        try:
            page.goto(url, wait_until='load')
            expect(entry).to_have_count(3)
            expect(entry.first).to_be_visible()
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
        require(entry.count() == 3 and entry.first.is_visible(), 'adult costs entry erased by late capability load')
        entry.nth(1).click()
        expect(send).to_be_visible()
        require(choices.count() == 6, 'expected three explicit binary questions')
        require(page.locator('html').get_attribute('lang') == lang, 'language not selected')
        require(page.locator('html').get_attribute('dir') == ('ltr' if lang == 'sv' else 'rtl'), 'direction not selected')

    def answer(values):
        for i, value in enumerate(values):
            choices.nth(i * 2 + (0 if value == 'yes' else 1)).click()

    def calls():
        return page.evaluate('feedbackAudit.calls')

    def mode(value):
        page.evaluate('(v) => {feedbackAudit.mode=v}', value)

    def expected(values):
        return {'method':'POST', 'payload':{'app_version':'0.5.0', 'language':lang,
                'flow':'private_person_adult_extra_costs',
                **dict(zip(KEYS, [v == 'yes' for v in values])), 'ratings':{}}}

    def one(values):
        require(calls() == [expected(values)], 'not exactly one minimal explicit-boolean adult_cost payload')

    def retained(values):
        for i, value in enumerate(values):
            expect(choices.nth(i * 2 + (0 if value == 'yes' else 1))).to_have_class('fb selected')

    start()
    if case == 'late_profile':
        require(calls() == [], 'unsolicited POST after focused entry')
    elif case == 'empty':
        send.click(); require(calls() == [], 'empty POST')
    elif case == 'partial':
        answer(('no',)); send.click(); require(calls() == [], 'partial POST')
    elif case == 'all_false':
        values = ('no', 'no', 'no')
        answer(values); send.click(); one(values)
        expect(status).to_have_text(sent)
    elif case == 'pending':
        answer(mixed); mode('pending')
        send.evaluate('(b) => {b.click(); b.click()}'); one(mixed)
        expect(send).to_be_disabled()
        for button in choices.all():
            expect(button).to_be_disabled()
        expect(status).not_to_have_text(sent)
        page.evaluate('feedbackAudit.pending[0]({ok:true,status:200})')
        expect(status).to_have_text(sent); expect(send).to_be_disabled()
    elif case == 'terminal':
        answer(mixed); send.click(); one(mixed)
        expect(status).to_have_text(sent)
        send.evaluate('(b) => b.click()'); one(mixed)
        expect(send).to_be_disabled()
    elif case in ('http_error_retry', 'rejection_retry', 'timeout_retry'):
        answer(mixed)
        mode({'http_error_retry':'error', 'rejection_retry':'reject', 'timeout_retry':'pending'}[case])
        if case == 'timeout_retry':
            page.clock.install()
        send.click(); one(mixed)
        if case == 'timeout_retry':
            expect(status).not_to_have_text(sent)
            page.clock.fast_forward(10001)
        expect(status).to_have_text(error); expect(send).to_be_enabled()
        retained(mixed)
        for button in choices.all():
            expect(button).to_be_enabled()
        mode('ok'); send.click(); expect(status).to_have_text(sent)
        require(calls() == [expected(mixed), expected(mixed)], 'retry lost answers or duplicated POST')
        expect(send).to_be_disabled()
    elif case == 'reset':
        answer(mixed); send.click(); one(mixed)
        expect(status).to_have_text(sent)
        start()
        expect(status).to_be_empty(); expect(send).to_be_enabled()
        require(page.locator('#main .fb.selected').count() == 0, 'reset retained answer')
        send.click(); require(calls() == [], 'reset sent unanswered POST')
    else:
        raise AssertionError('unknown adult_cost scenario')


MOBILITY_ROW = ('mobility_transport', 'mobility_transport', None, '0.6.5', 'mobility-transport-guidance.js', False)
MOBILITY_CASES = ('late_profile', 'empty', 'partial', 'all_false', 'pending', 'terminal',
                    'http_error_retry', 'rejection_retry', 'timeout_retry', 'reset')
MOBILITY_MESSAGES = {
    'sv': ('Feedbacken kunde inte skickas just nu.', 'Tack! Endast strukturerad produktfeedback skickades.'),
    'ar': ('تعذر إرسال الملاحظات الآن.', 'شكراً! أُرسلت فقط ملاحظات منظمة.'),
    'fa': ('ارسال بازخورد اکنون ممکن نیست.', 'سپاس! فقط بازخورد ساختاریافته ارسال شد.'),
}

def run_mobility_case(page, base, lang, case):
    send = page.locator('#main .btn.primary')
    status = page.locator('#main .status')
    choices = page.locator('#main .fbs .fb')
    error, sent = MOBILITY_MESSAGES[lang]
    mixed = ('no', 'yes', 'no')

    def start():
        # Direct handoff exercises the existing route; the late-profile scenario
        # also exercises the existing question/choice path.
        url = f'{base}/person-pilot.html?actor_type=private_person&focus=mobility_transport&lang={lang}'
        choose = case == 'late_profile'
        if not choose:
            url += '&trip_purpose=daily'
        entry = page.locator('#main button.choice').first if choose else send
        try:
            page.goto(url, wait_until='load')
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
        require(entry.count() == 1 and entry.is_visible(), 'mobility entry erased by late capability load')
        if choose:
            entry.click()
        expect(send).to_be_visible()
        require(choices.count() == 6, 'expected three explicit binary questions')
        require(page.locator('html').get_attribute('lang') == lang, 'language not selected')
        require(page.locator('html').get_attribute('dir') == ('ltr' if lang == 'sv' else 'rtl'), 'direction not selected')

    def answer(values):
        for i, value in enumerate(values):
            choices.nth(i * 2 + (0 if value == 'yes' else 1)).click()

    def calls():
        return page.evaluate('feedbackAudit.calls')

    def mode(value):
        page.evaluate('(v) => {feedbackAudit.mode=v}', value)

    def expected(values):
        return {'method':'POST', 'payload':{'app_version':'0.6.5', 'language':lang,
                'flow':'private_person_mobility_transport',
                **dict(zip(KEYS, [v == 'yes' for v in values])), 'ratings':{}}}

    def one(values):
        require(calls() == [expected(values)], 'not exactly one minimal explicit-boolean mobility payload')

    def retained(values):
        for i, value in enumerate(values):
            expect(choices.nth(i * 2 + (0 if value == 'yes' else 1))).to_have_attribute('aria-pressed', 'true')

    start()
    if case == 'late_profile':
        require(calls() == [], 'unsolicited POST after focused entry')
    elif case == 'empty':
        send.click(); require(calls() == [], 'empty POST')
    elif case == 'partial':
        answer(('no',)); send.click(); require(calls() == [], 'partial POST')
    elif case == 'all_false':
        values = ('no', 'no', 'no')
        answer(values); send.click(); one(values)
        expect(status).to_have_text(sent)
    elif case == 'pending':
        answer(mixed); mode('pending')
        send.evaluate('(b) => {b.click(); b.click()}'); one(mixed)
        expect(send).to_be_disabled()
        for button in choices.all():
            expect(button).to_be_disabled()
        expect(status).not_to_have_text(sent)
        page.evaluate('feedbackAudit.pending[0]({ok:true,status:200})')
        expect(status).to_have_text(sent); expect(send).to_be_disabled()
    elif case == 'terminal':
        answer(mixed); send.click(); one(mixed)
        expect(status).to_have_text(sent)
        send.evaluate('(b) => b.click()'); one(mixed)
        expect(send).to_be_disabled()
    elif case in ('http_error_retry', 'rejection_retry', 'timeout_retry'):
        answer(mixed)
        mode({'http_error_retry':'error', 'rejection_retry':'reject', 'timeout_retry':'pending'}[case])
        if case == 'timeout_retry':
            page.clock.install()
        send.click(); one(mixed)
        if case == 'timeout_retry':
            expect(status).not_to_have_text(sent)
            page.clock.fast_forward(10001)
        expect(status).to_have_text(error); expect(send).to_be_enabled()
        retained(mixed)
        for button in choices.all():
            expect(button).to_be_enabled()
        mode('ok'); send.click(); expect(status).to_have_text(sent)
        require(calls() == [expected(mixed), expected(mixed)], 'retry lost answers or duplicated POST')
        expect(send).to_be_disabled()
    elif case == 'reset':
        answer(mixed); send.click(); one(mixed)
        expect(status).to_have_text(sent)
        start()
        expect(status).to_be_empty(); expect(send).to_be_enabled()
        require(page.locator('#main .fb[aria-pressed="true"]').count() == 0, 'reset retained answer')
        send.click(); require(calls() == [], 'reset sent unanswered POST')
    else:
        raise AssertionError('unknown mobility scenario')


OLDER_HOME_ROW = ('older_home_support', 'older_home_support', None, '0.5.3', 'older-home-support-guidance.js', False)
OLDER_HOME_CASES = ('late_profile', 'empty', 'partial', 'all_false', 'pending', 'terminal',
                    'http_error_retry', 'rejection_retry', 'timeout_retry', 'reset')
OLDER_HOME_MESSAGES = {
    'sv': ('Feedbacken kunde inte skickas just nu.', 'Tack! Endast strukturerad produktfeedback skickades.'),
    'ar': ('تعذر إرسال الملاحظات الآن.', 'شكراً! أُرسلت فقط ملاحظات منتج منظمة.'),
    'fa': ('ارسال بازخورد اکنون ممکن نیست.', 'سپاس! فقط بازخورد ساختاریافته محصول ارسال شد.'),
}

def run_older_home_case(page, base, lang, case):
    send = page.locator('#main .btn.primary')
    status = page.locator('#main .status')
    choices = page.locator('#main .fbs .fb')
    error, sent = OLDER_HOME_MESSAGES[lang]
    mixed = ('no', 'yes', 'no')

    def start():
        # Direct handoff exercises the existing route; the late-profile scenario
        # also exercises the existing question/choice path.
        url = f'{base}/person-pilot.html?actor_type=private_person&focus=older_home_support&lang={lang}'
        choose = case == 'late_profile'
        if not choose:
            url += '&support_need=social_care'
        entry = page.locator('#main button.choice').first if choose else send
        try:
            page.goto(url, wait_until='load')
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
        require(entry.count() == 1 and entry.is_visible(), 'older home entry erased by late capability load')
        if choose:
            entry.click()
        expect(send).to_be_visible()
        require(choices.count() == 6, 'expected three explicit binary questions')
        require(page.locator('html').get_attribute('lang') == lang, 'language not selected')
        require(page.locator('html').get_attribute('dir') == ('ltr' if lang == 'sv' else 'rtl'), 'direction not selected')

    def answer(values):
        for i, value in enumerate(values):
            choices.nth(i * 2 + (0 if value == 'yes' else 1)).click()

    def calls():
        return page.evaluate('feedbackAudit.calls')

    def mode(value):
        page.evaluate('(v) => {feedbackAudit.mode=v}', value)

    def expected(values):
        return {'method':'POST', 'payload':{'app_version':'0.5.3', 'language':lang,
                'flow':'private_person_older_home_support',
                **dict(zip(KEYS, [v == 'yes' for v in values])), 'ratings':{}}}

    def one(values):
        require(calls() == [expected(values)], 'not exactly one minimal explicit-boolean older home payload')

    def retained(values):
        for i, value in enumerate(values):
            expect(choices.nth(i * 2 + (0 if value == 'yes' else 1))).to_have_class('fb selected')

    start()
    if case == 'late_profile':
        require(calls() == [], 'unsolicited POST after focused entry')
    elif case == 'empty':
        send.click(); require(calls() == [], 'empty POST')
    elif case == 'partial':
        answer(('no',)); send.click(); require(calls() == [], 'partial POST')
    elif case == 'all_false':
        values = ('no', 'no', 'no')
        answer(values); send.click(); one(values)
        expect(status).to_have_text(sent)
    elif case == 'pending':
        answer(mixed); mode('pending')
        send.evaluate('(b) => {b.click(); b.click()}'); one(mixed)
        expect(send).to_be_disabled()
        for button in choices.all():
            expect(button).to_be_disabled()
        expect(status).not_to_have_text(sent)
        page.evaluate('feedbackAudit.pending[0]({ok:true,status:200})')
        expect(status).to_have_text(sent); expect(send).to_be_disabled()
    elif case == 'terminal':
        answer(mixed); send.click(); one(mixed)
        expect(status).to_have_text(sent)
        send.evaluate('(b) => b.click()'); one(mixed)
        expect(send).to_be_disabled()
    elif case in ('http_error_retry', 'rejection_retry', 'timeout_retry'):
        answer(mixed)
        mode({'http_error_retry':'error', 'rejection_retry':'reject', 'timeout_retry':'pending'}[case])
        if case == 'timeout_retry':
            page.clock.install()
        send.click(); one(mixed)
        if case == 'timeout_retry':
            expect(status).not_to_have_text(sent)
            page.clock.fast_forward(10001)
        expect(status).to_have_text(error); expect(send).to_be_enabled()
        retained(mixed)
        for button in choices.all():
            expect(button).to_be_enabled()
        mode('ok'); send.click(); expect(status).to_have_text(sent)
        require(calls() == [expected(mixed), expected(mixed)], 'retry lost answers or duplicated POST')
        expect(send).to_be_disabled()
    elif case == 'reset':
        answer(mixed); send.click(); one(mixed)
        expect(status).to_have_text(sent)
        start()
        expect(status).to_be_empty(); expect(send).to_be_enabled()
        require(page.locator('#main .fb.selected').count() == 0, 'reset retained answer')
        send.click(); require(calls() == [], 'reset sent unanswered POST')
    else:
        raise AssertionError('unknown older home scenario')


CHILD_MAINTENANCE_ROW = ('child_maintenance', 'child_maintenance', None, '0.5.1', 'child-maintenance-guidance.js', False)
CHILD_MAINTENANCE_CASES = ('late_profile', 'empty', 'partial', 'all_false', 'pending', 'terminal',
                    'http_error_retry', 'rejection_retry', 'timeout_retry', 'reset')
CHILD_MAINTENANCE_MESSAGES = {
    'sv': ('Feedbacken kunde inte skickas just nu.', 'Tack! Endast strukturerad produktfeedback skickades.'),
    'ar': ('تعذر إرسال الملاحظات الآن.', 'شكراً! أرسلنا فقط ملاحظات منتج منظمة.'),
    'fa': ('ارسال بازخورد اکنون ممکن نیست.', 'سپاس! فقط بازخورد ساختاریافته محصول ارسال شد.'),
}

def run_child_maintenance_case(page, base, lang, case):
    send = page.locator('#main .btn.primary')
    status = page.locator('#main .status')
    choices = page.locator('#main .fbs .fb')
    error, sent = CHILD_MAINTENANCE_MESSAGES[lang]
    mixed = ('no', 'yes', 'no')

    def start():
        # Existing focused handoff, then choose the equal-residence result.
        # Assert the real entry survives the delayed capability response.
        url = f'{base}/person-pilot.html?actor_type=private_person&focus=child_maintenance&lang={lang}'
        entry = page.locator('#main button.choice[data-value="equal"]')
        try:
            page.goto(url, wait_until='load')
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
        require(entry.count() == 1 and entry.is_visible(), 'child maintenance entry erased by late capability load')
        entry.click()
        expect(send).to_be_visible()
        require(choices.count() == 6, 'expected three explicit binary questions')
        require(page.locator('html').get_attribute('lang') == lang, 'language not selected')
        require(page.locator('html').get_attribute('dir') == ('ltr' if lang == 'sv' else 'rtl'), 'direction not selected')

    def answer(values):
        for i, value in enumerate(values):
            choices.nth(i * 2 + (0 if value == 'yes' else 1)).click()

    def calls():
        return page.evaluate('feedbackAudit.calls')

    def mode(value):
        page.evaluate('(v) => {feedbackAudit.mode=v}', value)

    def expected(values):
        return {'method':'POST', 'payload':{'app_version':'0.5.1', 'language':lang,
                'flow':'private_person_child_maintenance',
                **dict(zip(KEYS, [v == 'yes' for v in values])), 'ratings':{}}}

    def one(values):
        require(calls() == [expected(values)], 'not exactly one minimal explicit-boolean child maintenance payload')

    def retained(values):
        for i, value in enumerate(values):
            expect(choices.nth(i * 2 + (0 if value == 'yes' else 1))).to_have_class('fb selected')

    start()
    if case == 'late_profile':
        require(calls() == [], 'unsolicited POST after focused entry')
    elif case == 'empty':
        send.click(); require(calls() == [], 'empty POST')
    elif case == 'partial':
        answer(('no',)); send.click(); require(calls() == [], 'partial POST')
    elif case == 'all_false':
        values = ('no', 'no', 'no')
        answer(values); send.click(); one(values)
        expect(status).to_have_text(sent)
    elif case == 'pending':
        answer(mixed); mode('pending')
        send.evaluate('(b) => {b.click(); b.click()}'); one(mixed)
        expect(send).to_be_disabled()
        for button in choices.all():
            expect(button).to_be_disabled()
        expect(status).not_to_have_text(sent)
        page.evaluate('feedbackAudit.pending[0]({ok:true,status:200})')
        expect(status).to_have_text(sent); expect(send).to_be_disabled()
    elif case == 'terminal':
        answer(mixed); send.click(); one(mixed)
        expect(status).to_have_text(sent)
        send.evaluate('(b) => b.click()'); one(mixed)
        expect(send).to_be_disabled()
    elif case in ('http_error_retry', 'rejection_retry', 'timeout_retry'):
        answer(mixed)
        mode({'http_error_retry':'error', 'rejection_retry':'reject', 'timeout_retry':'pending'}[case])
        if case == 'timeout_retry':
            page.clock.install()
        send.click(); one(mixed)
        if case == 'timeout_retry':
            expect(status).not_to_have_text(sent)
            page.clock.fast_forward(10001)
        expect(status).to_have_text(error); expect(send).to_be_enabled()
        retained(mixed)
        for button in choices.all():
            expect(button).to_be_enabled()
        mode('ok'); send.click(); expect(status).to_have_text(sent)
        require(calls() == [expected(mixed), expected(mixed)], 'retry lost answers or duplicated POST')
        expect(send).to_be_disabled()
    elif case == 'reset':
        answer(mixed); send.click(); one(mixed)
        expect(status).to_have_text(sent)
        start()
        expect(status).to_be_empty(); expect(send).to_be_enabled()
        require(page.locator('#main .fb.selected').count() == 0, 'reset retained answer')
        send.click(); require(calls() == [], 'reset sent unanswered POST')
    else:
        raise AssertionError('unknown child maintenance scenario')


JOB_PREMIUM_ROW = ('job_premium', 'job_premium', None, '0.5.0', 'job-premium-guidance.js', False)
JOB_PREMIUM_CASES = ('late_profile', 'empty', 'partial', 'all_false', 'pending', 'terminal',
                    'http_error_retry', 'rejection_retry', 'timeout_retry', 'reset')
JOB_PREMIUM_MESSAGES = {
    'sv': ('Feedbacken kunde inte skickas just nu.', 'Tack! Endast strukturerad produktfeedback skickades.'),
    'ar': ('تعذر إرسال الملاحظات الآن.', 'شكراً! أرسلنا فقط ملاحظات منتج منظمة.'),
    'fa': ('ارسال بازخورد اکنون ممکن نیست.', 'سپاس! فقط بازخورد ساختاریافته محصول ارسال شد.'),
}

def run_job_premium_case(page, base, lang, case):
    send = page.locator('#main .btn.primary')
    status = page.locator('#main .status')
    choices = page.locator('#main .fbs .fb')
    error, sent = JOB_PREMIUM_MESSAGES[lang]
    mixed = ('no', 'yes', 'no')

    def start():
        # Existing focused handoff, then answer history, salary and household.
        # Assert the real entry survives the delayed capability response.
        url = f'{base}/person-pilot.html?actor_type=private_person&focus=job_premium&lang={lang}'
        entry = page.locator('#main button.choice[data-value="yes"]')
        try:
            page.goto(url, wait_until='load')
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
        require(entry.count() == 1 and entry.is_visible(), 'job premium entry erased by late capability load')
        entry.click()  # history
        entry.click()  # salary
        page.locator('#main button.choice[data-value="no"]').click()  # household
        expect(send).to_be_visible()
        require(choices.count() == 6, 'expected three explicit binary questions')
        require(page.locator('html').get_attribute('lang') == lang, 'language not selected')
        require(page.locator('html').get_attribute('dir') == ('ltr' if lang == 'sv' else 'rtl'), 'direction not selected')

    def answer(values):
        for i, value in enumerate(values):
            choices.nth(i * 2 + (0 if value == 'yes' else 1)).click()

    def calls():
        return page.evaluate('feedbackAudit.calls')

    def mode(value):
        page.evaluate('(v) => {feedbackAudit.mode=v}', value)

    def expected(values):
        return {'method':'POST', 'payload':{'app_version':'0.5.0', 'language':lang,
                'flow':'private_person_job_premium',
                **dict(zip(KEYS, [v == 'yes' for v in values])), 'ratings':{}}}

    def one(values):
        require(calls() == [expected(values)], 'not exactly one minimal explicit-boolean job premium payload')

    def retained(values):
        for i, value in enumerate(values):
            expect(choices.nth(i * 2 + (0 if value == 'yes' else 1))).to_have_class('fb selected')

    start()
    if case == 'late_profile':
        require(calls() == [], 'unsolicited POST after focused entry')
    elif case == 'empty':
        send.click(); require(calls() == [], 'empty POST')
    elif case == 'partial':
        answer(('no',)); send.click(); require(calls() == [], 'partial POST')
    elif case == 'all_false':
        values = ('no', 'no', 'no')
        answer(values); send.click(); one(values)
        expect(status).to_have_text(sent)
    elif case == 'pending':
        answer(mixed); mode('pending')
        send.evaluate('(b) => {b.click(); b.click()}'); one(mixed)
        expect(send).to_be_disabled()
        for button in choices.all():
            expect(button).to_be_disabled()
        expect(status).not_to_have_text(sent)
        page.evaluate('feedbackAudit.pending[0]({ok:true,status:200})')
        expect(status).to_have_text(sent); expect(send).to_be_disabled()
    elif case == 'terminal':
        answer(mixed); send.click(); one(mixed)
        expect(status).to_have_text(sent)
        send.evaluate('(b) => b.click()'); one(mixed)
        expect(send).to_be_disabled()
    elif case in ('http_error_retry', 'rejection_retry', 'timeout_retry'):
        answer(mixed)
        mode({'http_error_retry':'error', 'rejection_retry':'reject', 'timeout_retry':'pending'}[case])
        if case == 'timeout_retry':
            page.clock.install()
        send.click(); one(mixed)
        if case == 'timeout_retry':
            expect(status).not_to_have_text(sent)
            page.clock.fast_forward(10001)
        expect(status).to_have_text(error); expect(send).to_be_enabled()
        retained(mixed)
        for button in choices.all():
            expect(button).to_be_enabled()
        mode('ok'); send.click(); expect(status).to_have_text(sent)
        require(calls() == [expected(mixed), expected(mixed)], 'retry lost answers or duplicated POST')
        expect(send).to_be_disabled()
    elif case == 'reset':
        answer(mixed); send.click(); one(mixed)
        expect(status).to_have_text(sent)
        start()
        expect(status).to_be_empty(); expect(send).to_be_enabled()
        require(page.locator('#main .fb.selected').count() == 0, 'reset retained answer')
        send.click(); require(calls() == [], 'reset sent unanswered POST')
    else:
        raise AssertionError('unknown job premium scenario')


CASES = ('empty', 'partial', 'all_false', 'pending', 'terminal', 'http_error_retry', 'rejection_retry', 'timeout_retry', 'reset')
server = ThreadingHTTPServer(('127.0.0.1', 0), lambda *a, **kw: Quiet(*a, directory=str(SITE), **kw))
threading.Thread(target=server.serve_forever, daemon=True).start()
base = f'http://127.0.0.1:{server.server_port}'
results = []
try:
    with sync_playwright() as p:
        browser = getattr(p, ENGINE).launch(headless=True)
        browser_version = browser.version
        for row in FLOWS + (PENSION_ROW, DISABILITY_ROW, ADULT_COST_ROW, MOBILITY_ROW, OLDER_HOME_ROW, CHILD_MAINTENANCE_ROW, JOB_PREMIUM_ROW):
            for lang in ('sv', 'ar', 'fa'):
                for case in (PENSION_CASES if row == PENSION_ROW else DISABILITY_CASES if row == DISABILITY_ROW else ADULT_COST_CASES if row == ADULT_COST_ROW else MOBILITY_CASES if row == MOBILITY_ROW else OLDER_HOME_CASES if row == OLDER_HOME_ROW else CHILD_MAINTENANCE_CASES if row == CHILD_MAINTENANCE_ROW else JOB_PREMIUM_CASES if row == JOB_PREMIUM_ROW else CASES + (('stale_panel',) if row[0] == 'unemployed_sick' else ())):
                    ctx = browser.new_context(viewport={'width':390,'height':900}, service_workers='block')
                    ctx.add_init_script(STUB)
                    ctx.route('**/*', lambda route: route.continue_() if urlsplit(route.request.url).netloc == urlsplit(base).netloc else route.abort())
                    page = ctx.new_page(); page.set_default_timeout(2500)
                    errors = []
                    page.on('pageerror', lambda exc: errors.append(str(exc)))
                    result = {'flow':row[0], 'language':lang, 'case':case}
                    try:
                        if row == PENSION_ROW:
                            run_pension_case(page, base, lang, case)
                        elif row == DISABILITY_ROW:
                            run_disability_case(page, base, lang, case)
                        elif row == ADULT_COST_ROW:
                            run_adult_cost_case(page, base, lang, case)
                        elif row == MOBILITY_ROW:
                            run_mobility_case(page, base, lang, case)
                        elif row == OLDER_HOME_ROW:
                            run_older_home_case(page, base, lang, case)
                        elif row == CHILD_MAINTENANCE_ROW:
                            run_child_maintenance_case(page, base, lang, case)
                        elif row == JOB_PREMIUM_ROW:
                            run_job_premium_case(page, base, lang, case)
                        else:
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
          'built_sha256':{row[4]:hashlib.sha256((SITE/'client'/row[4]).read_bytes()).hexdigest() for row in FLOWS + (PENSION_ROW, DISABILITY_ROW, ADULT_COST_ROW, MOBILITY_ROW, OLDER_HOME_ROW, CHILD_MAINTENANCE_ROW, JOB_PREMIUM_ROW)},
          'expected':len(FLOWS)*3*len(CASES)+3+3*len(PENSION_CASES)+3*len(DISABILITY_CASES)+3*len(ADULT_COST_CASES) +3*len(MOBILITY_CASES)+3*len(OLDER_HOME_CASES)+3*len(CHILD_MAINTENANCE_CASES)+3*len(JOB_PREMIUM_CASES), 'executed':len(results),
          'setup_errors':sum(r['status']=='SETUP_ERROR' for r in results),
          'passed':sum(r['status']=='PASS' for r in results), 'results':results}
OUT.write_text(json.dumps(report, ensure_ascii=False, indent=2)+'\n')
print(json.dumps(report, ensure_ascii=False, indent=2))
sys.exit(0 if report['passed']==report['expected'] else 1)
