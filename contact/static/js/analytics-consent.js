(() => {
    'use strict';
    const root = document.getElementById('avonmoor-analytics-consent');
    if (!root || !['www.avonmoor.co.uk', 'avonmoor.co.uk'].includes(location.hostname)) return;
    const panel = root.querySelector('.analytics-consent-panel');
    const settings = root.querySelector('.analytics-consent-settings');
    const cookieName = 'avonmoor_analytics_v1';
    const publicPaths = new Set([
        '/', '/garden-property-maintenance/', '/rainwater-harvesting/', '/emergency-water/',
        '/contact/', '/privacy/', '/rainwater-calculator/', '/rainwater-calculator/measure-roof/',
        '/rainwater-calculator/results/', '/rainwater-calculator/unlock-results/', '/rainwater-calculator/thanks/'
    ]);
    const events = new Set([
        'avonmoor_phone_click', 'avonmoor_garden_enquiry', 'avonmoor_rainwater_enquiry',
        'avonmoor_emergency_enquiry', 'avonmoor_other_enquiry', 'avonmoor_calculator_complete',
        'avonmoor_estimate_unlocked', 'avonmoor_survey_requested'
    ]);
    const queryAllowed = (key, value) => {
        if (key === 'success') return value === '1';
        if (key === 'service') return ['garden','property','rainwater'].includes(value);
        if (key === 'interest') return ['emergency-kit-1000l','tank-resilience-addon'].includes(value);
        // Only simple campaign labels, never arbitrary URL parameters or form fields.
        return ['utm_source','utm_medium','utm_campaign','utm_content','utm_term'].includes(key)
            && /^[a-zA-Z0-9_-]{1,64}$/.test(value) && !/\d{7,}/.test(value);
    };
    const safeHere = () => {
        const url = new URL(location.href);
        return publicPaths.has(url.pathname)
            && (!url.hash || /^#[a-zA-Z_-]{1,40}$/.test(url.hash))
            && [...url.searchParams].every(([key,value]) => queryAllowed(key,value));
    };
    const safeReferrer = () => {
        if (!document.referrer) return true;
        try {
            const url = new URL(document.referrer);
            if (url.origin === location.origin) {
                return publicPaths.has(url.pathname) && !url.hash
                    && [...url.searchParams].every(([key,value]) => queryAllowed(key,value));
            }
            return url.pathname === '/' && !url.search && !url.hash;
        } catch (_) { return false; }
    };
    function getChoice() {
        const entry = document.cookie.split('; ').find(row => row.startsWith(cookieName + '='));
        return entry ? entry.split('=')[1] : '';
    }
    function storeChoice(choice) {
        document.cookie = cookieName + '=' + choice + '; Max-Age=15552000; Path=/; SameSite=Lax; Secure';
    }
    let loaded = false;
    function track(event) {
        if (loaded && getChoice() === 'allow' && events.has(event)) window.dataLayer.push({event});
    }
    function loadTags() {
        if (loaded || getChoice() !== 'allow' || !safeHere() || !safeReferrer()) return;
        loaded = true;
        window.dataLayer = window.dataLayer || [];
        const gtag = function() { window.dataLayer.push(arguments); };
        gtag('consent', 'default', {analytics_storage:'denied', ad_storage:'denied', ad_user_data:'denied', ad_personalization:'denied'});
        gtag('consent', 'update', {analytics_storage:'granted', ad_storage:'denied', ad_user_data:'denied', ad_personalization:'denied'});
        gtag('set', {allow_google_signals:false, allow_ad_personalization_signals:false});
        window.dataLayer.push({'gtm.start': Date.now(), event:'gtm.js'});
        const script = document.createElement('script');
        script.async = true;
        script.src = 'https://www.googletagmanager.com/gtm.js?id=GTM-PXSM5QDC';
        document.head.appendChild(script);
    }
    function clearAnalyticsCookies() {
        for (const name of document.cookie.split('; ').map(row => row.split('=')[0])) {
            if (name === '_ga' || name.startsWith('_ga_')) {
                for (const domain of ['', '; Domain=.avonmoor.co.uk']) {
                    document.cookie = name + '=; Max-Age=0; Path=/; Secure; SameSite=Lax' + domain;
                }
            }
        }
    }
    function setPanel(open) {
        panel.hidden = !open;
        settings.setAttribute('aria-expanded', String(open));
    }
    root.hidden = false;
    const initial = getChoice();
    setPanel(initial !== 'allow' && initial !== 'deny');
    if (initial === 'allow') {
        loadTags();
        track(root.dataset.event);
    }
    settings.addEventListener('click', () => {
        setPanel(panel.hidden);
        if (!panel.hidden) panel.querySelector('button').focus();
    });
    panel.addEventListener('click', event => {
        const button = event.target.closest('button[data-consent]');
        if (!button) return;
        const choice = button.dataset.consent;
        if (!['allow','deny'].includes(choice)) return;
        storeChoice(choice);
        setPanel(false);
        settings.focus();
        if (choice === 'allow') {
            loadTags();
        } else {
            window['ga-disable-G-6BERH7HQ6M'] = true;
            clearAnalyticsCookies();
            // Unload already-running third-party tags on withdrawal.
            if (loaded) location.reload();
        }
    });
    document.addEventListener('click', event => {
        const link = event.target.closest('a[href^="tel:"]');
        if (link && link.getAttribute('href') === 'tel:+441364223349') track('avonmoor_phone_click');
    });
})();
