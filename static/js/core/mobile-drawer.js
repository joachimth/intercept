// The sidebar is a slide-in drawer below 1024 px. This wires the menu
// button to it; without it the sidebar (device, start, settings) cannot be
// reached on a phone.
(function () {
    'use strict';

    function init() {
        const button = document.getElementById('hamburgerBtn');
        const sidebar = document.getElementById('mainSidebar');
        const overlay = document.getElementById('drawerOverlay');
        if (!button || !sidebar || !overlay) return;

        // The overlay has to share the sidebar's stacking context, or it is
        // drawn on top of the open drawer and swallows every tap in it.
        if (sidebar.parentNode && overlay.parentNode !== sidebar.parentNode) {
            sidebar.parentNode.insertBefore(overlay, sidebar);
        }

        function open() {
            sidebar.classList.add('open');
            overlay.classList.add('visible');
            button.classList.add('active');
            button.setAttribute('aria-expanded', 'true');
            document.body.style.overflow = 'hidden';
        }

        function close() {
            if (!sidebar.classList.contains('open')) return;
            sidebar.classList.remove('open');
            overlay.classList.remove('visible');
            button.classList.remove('active');
            button.setAttribute('aria-expanded', 'false');
            document.body.style.overflow = '';
        }

        function toggle() {
            if (sidebar.classList.contains('open')) close();
            else open();
        }

        button.setAttribute('aria-expanded', 'false');
        button.addEventListener('click', toggle);
        overlay.addEventListener('click', close);
        document.addEventListener('keydown', (event) => {
            if (event.key === 'Escape') close();
        });
        window.addEventListener('resize', () => {
            if (window.innerWidth >= 1024) close();
        });
        // Starting something is the reason the drawer was opened: get out
        // of the way so the result can be seen.
        sidebar.addEventListener('click', (event) => {
            if (event.target.closest && event.target.closest('.run-btn')) close();
        });

        window.toggleMobileDrawer = toggle;
        window.closeMobileDrawer = close;
    }

    if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', init);
    else init();
})();
