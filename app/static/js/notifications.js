/* Campana de notificaciones del header.
 *
 * Junta las novedades del admin y el estado de las órdenes hechas en ESTE
 * navegador (la página de la orden registra su número aquí solo si la compra se
 * hizo en este navegador). Todo texto se pinta con textContent: lo que escribe
 * el admin o el proveedor nunca se interpreta como HTML.
 */
(function () {
    'use strict';

    var bell = document.getElementById('notifToggle');
    var panel = document.getElementById('notifPanel');
    var listEl = document.getElementById('notifList');
    var badge = document.getElementById('notifBadge');
    var closeBtn = document.getElementById('notifClose');
    if (!bell || !panel || !listEl || !badge) return;

    var ORDERS_KEY = '3s_orders';
    var SEEN_KEY = '3s_notif_seen';
    var URGENT_DISMISSED_KEY = '3s_urgent_popup_dismissed';
    var MAX_ORDERS = 15;
    var POLL_MS = 60000;
    var FIRST_VISIT_WINDOW_MS = 7 * 24 * 3600 * 1000;

    var items = [];
    var unreadIds = {};      // avisos que estaban sin leer al abrir el panel
    var pollTimer = null;
    var urgentPopupEl = null;
    var urgentPopupItemId = '';
    var urgentPopupChecked = false;
    var urgentPopupPreviousFocus = null;
    var focusNotifId = '';

    // ── almacenamiento (puede no estar disponible: modo privado, etc.) ───────
    function read(key) {
        try { return JSON.parse(window.localStorage.getItem(key)); } catch (e) { return null; }
    }
    function write(key, value) {
        try { window.localStorage.setItem(key, JSON.stringify(value)); } catch (e) { /* sin almacenamiento */ }
    }
    function lastSeen() {
        var stored = Number(read(SEEN_KEY));
        return stored > 0 ? stored : Date.now() - FIRST_VISIT_WINDOW_MS;
    }

    function registerOrder(number) {
        number = String(number || '').trim();
        if (!/^[0-9A-Za-z]{4,20}$/.test(number)) return;
        var orders = (read(ORDERS_KEY) || []).filter(function (n) { return n !== number; });
        orders.push(number);
        write(ORDERS_KEY, orders.slice(-MAX_ORDERS));
    }
    if (window.OWN_ORDER_NUMBER) registerOrder(window.OWN_ORDER_NUMBER);

    // ── pintado ──────────────────────────────────────────────────────────────
    function relativeTime(iso) {
        var then = Date.parse(iso);
        if (!then) return '';
        var diff = Math.max(0, Date.now() - then) / 1000;
        if (diff < 60) return 'ahora';
        if (diff < 3600) return 'hace ' + Math.floor(diff / 60) + ' min';
        if (diff < 86400) return 'hace ' + Math.floor(diff / 3600) + ' h';
        if (diff < 7 * 86400) return 'hace ' + Math.floor(diff / 86400) + ' d';
        return new Date(then).toLocaleDateString('es-VE', { day: '2-digit', month: 'short' });
    }

    // Íconos propios (en vez de emojis): cada aviso lleva un cuadrito de cristal rojo, blanco o negro con su dibujo.
    var SVG_NS = 'http://www.w3.org/2000/svg';
    var ICONS = {
        check: ['M20 12a8 8 0 1 1-16 0 8 8 0 0 1 16 0z', 'm8.5 12.2 2.4 2.4 4.7-4.9'],
        alert: ['M12 4.2 2.8 19.8h18.4z', 'M12 10v4.2', 'M12 17.3v.1'],
        cross: ['M20 12a8 8 0 1 1-16 0 8 8 0 0 1 16 0z', 'm9.2 9.2 5.6 5.6', 'm14.8 9.2-5.6 5.6'],
        mail: ['M5 5.5h14a2 2 0 0 1 2 2v9a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-9a2 2 0 0 1 2-2z', 'm3.5 8 8.5 5.8L20.5 8'],
        megaphone: ['M4 10v4a1 1 0 0 0 1 1h2.2l5.3 4V5L7.2 9H5a1 1 0 0 0-1 1z', 'M16 9.2a4 4 0 0 1 0 5.6', 'M19 6.5a8 8 0 0 1 0 11'],
        clock: ['M20 12a8 8 0 1 1-16 0 8 8 0 0 1 16 0z', 'M12 7.5V12l3 1.8']
    };
    // Color según el proceso de la orden: en proceso = amarillo, aprobada = verde, rechazada = rojo. Los avisos que no
    // son de una orden (novedades y mensajes del equipo) van en tono neutro. El mismo color lo llevan el ícono, la
    // etiqueta del título y el botón "Ver mi orden" (clases st-wait / st-ok / st-bad / st-neutral).
    function isIncompleteItem(item) {
        return item && item.kind === 'order' && (
            item.order_state === 'incomplete' || /-incomplete$/.test(String(item.id || ''))
        );
    }
    function isRejectedItem(item) {
        return item && item.kind === 'order' && (
            item.order_state === 'rejected' || /-rejected$/.test(String(item.id || ''))
        );
    }
    function isPlayerFixItem(item) {
        return item && item.kind === 'order' && (
            item.order_state === 'player' || /-player$/.test(String(item.id || ''))
        );
    }
    // Popup urgente al entrar: solo mensajes del admin y órdenes pendientes
    // que el cliente debe corregir/completar. Las rechazadas NO salen aquí:
    // siguen apareciendo normal en la campana.
    function isAdminMessageItem(item) {
        return !!(item && item.kind === 'message' && item.order_number);
    }
    function isPendingFixItem(item) {
        return !!(item && item.kind === 'order' && (
            item.order_state === 'player' || item.order_state === 'incomplete'
        ));
    }
    function isUrgentNotificationItem(item) {
        return !!(item && item.id && (isAdminMessageItem(item) || isPendingFixItem(item)));
    }
    function statusOf(item) {
        if (item.kind !== 'order') return 'neutral';
        if (isIncompleteItem(item)) return 'incomplete';
        if (isPlayerFixItem(item)) return 'player';
        if (item.level === 'success') return 'ok';
        if (item.level === 'danger') return 'bad';
        return 'wait';
    }
    function iconSpec(item) {
        if (item.kind === 'support') return { name: 'mail', tone: 'white' };
        if (item.level === 'success') return { name: 'check', tone: '' };
        if (item.level === 'warning') return { name: 'alert', tone: '' };
        if (item.level === 'danger') return { name: 'cross', tone: '' };
        if (item.kind === 'message') return { name: 'mail', tone: 'white' };
        if (item.kind === 'broadcast') return { name: 'megaphone', tone: 'black' };
        return { name: 'clock', tone: '' };
    }
    function buildIcon(item) {
        var spec = iconSpec(item);
        var icon = document.createElement('span');
        icon.className = 'notif-icon' + (spec.tone ? ' ic-' + spec.tone : '');
        icon.setAttribute('aria-hidden', 'true');
        var svg = document.createElementNS(SVG_NS, 'svg');
        svg.setAttribute('viewBox', '0 0 24 24');
        ICONS[spec.name].forEach(function (d) {
            var path = document.createElementNS(SVG_NS, 'path');
            path.setAttribute('d', d);
            svg.appendChild(path);
        });
        icon.appendChild(svg);
        return icon;
    }

    // Solo rutas de la tienda o http(s): nunca "javascript:" ni otros esquemas.
    function safeHref(url) {
        url = String(url || '').trim();
        if (/^\/(?!\/)/.test(url) || /^https?:\/\//i.test(url)) return url;
        return '';
    }

    // ── popup de notificación urgente al entrar ─────────────────────────────
    function urgentDismissedIds() {
        var stored = read(URGENT_DISMISSED_KEY);
        return Array.isArray(stored) ? stored : [];
    }
    function isUrgentDismissed(id) {
        return !!id && urgentDismissedIds().indexOf(id) !== -1;
    }
    function markUrgentDismissed(id) {
        if (!id) return;
        var ids = urgentDismissedIds().filter(function (x) { return x !== id; });
        ids.push(id);
        write(URGENT_DISMISSED_KEY, ids.slice(-30));
    }
    function shouldOfferUrgentPopup() {
        var path = (window.location && window.location.pathname) || '';
        if (path.indexOf('/admin') === 0) return false;
        if (path.indexOf('/checkout') === 0) return false;
        return true;
    }
    function latestUrgentItem() {
        var seen = lastSeen();
        var best = null;
        var bestTime = -1;
        items.forEach(function (item) {
            if (!isUrgentNotificationItem(item)) return;
            if (isUrgentDismissed(item.id)) return;
            var t = Date.parse(item.at) || 0;
            if (t <= seen) return;  // ya se vio en la campana
            if (t > bestTime) { best = item; bestTime = t; }
        });
        return best;
    }
    function ensureUrgentPopup() {
        if (urgentPopupEl) return urgentPopupEl;
        var overlay = document.createElement('div');
        overlay.id = 'urgentOrderPopup';
        overlay.className = 'urgent-notif-overlay';
        overlay.hidden = true;
        overlay.setAttribute('role', 'dialog');
        overlay.setAttribute('aria-modal', 'true');
        overlay.setAttribute('aria-labelledby', 'urgentNotifTitle');
        overlay.setAttribute('aria-describedby', 'urgentNotifText');

        var card = document.createElement('div');
        card.className = 'urgent-notif-card';

        var close = document.createElement('button');
        close.type = 'button';
        close.className = 'urgent-notif-close';
        close.setAttribute('aria-label', 'Cerrar aviso');
        close.textContent = '\u00d7';

        var icon = document.createElement('div');
        icon.className = 'urgent-notif-icon';
        icon.setAttribute('aria-hidden', 'true');
        icon.innerHTML = '<svg viewBox="0 0 24 24" width="28" height="28" aria-hidden="true" focusable="false">' +
            '<path d="M18 8a6 6 0 0 0-12 0c0 7-3 9-3 9h18s-3-2-3-9"></path>' +
            '<path d="M13.73 21a2 2 0 0 1-3.46 0"></path></svg>';

        var kicker = document.createElement('span');
        kicker.className = 'urgent-notif-kicker';
        kicker.textContent = 'Aviso importante de tu pedido';

        var title = document.createElement('h3');
        title.id = 'urgentNotifTitle';
        title.textContent = 'Tienes una notificación urgente sobre tu última orden';

        var desc = document.createElement('p');
        desc.id = 'urgentNotifText';
        desc.className = 'urgent-notif-text';
        desc.textContent = 'Toca aquí para abrir la campana y ver el motivo.';

        var action = document.createElement('button');
        action.type = 'button';
        action.className = 'urgent-notif-action';
        action.textContent = 'Ver notificación';

        card.appendChild(close);
        card.appendChild(icon);
        card.appendChild(kicker);
        card.appendChild(title);
        card.appendChild(desc);
        card.appendChild(action);
        overlay.appendChild(card);
        document.body.appendChild(overlay);

        close.addEventListener('click', function (ev) {
            ev.stopPropagation();
            closeUrgentPopup(true);
        });
        card.addEventListener('click', function () { openUrgentNotification(); });
        action.addEventListener('click', function (ev) {
            ev.stopPropagation();
            openUrgentNotification();
        });
        overlay.addEventListener('click', function (ev) {
            if (ev.target === overlay) closeUrgentPopup(true);
        });
        document.addEventListener('keydown', function (ev) {
            if (ev.key === 'Escape' && urgentPopupEl && !urgentPopupEl.hidden) closeUrgentPopup(true);
        });
        urgentPopupEl = overlay;
        return overlay;
    }
    function showUrgentPopup(item) {
        urgentPopupItemId = (item && item.id) || '';
        if (urgentPopupItemId) markUrgentDismissed(urgentPopupItemId);
        var overlay = ensureUrgentPopup();
        urgentPopupPreviousFocus = document.activeElement || null;
        overlay.hidden = false;
        window.requestAnimationFrame(function () {
            if (urgentPopupEl) urgentPopupEl.classList.add('is-open');
        });
        document.body.classList.add('urgent-notif-popup-open');
        var action = overlay.querySelector('.urgent-notif-action');
        if (action) {
            try { action.focus({ preventScroll: true }); } catch (e) {
                try { action.focus(); } catch (_) {}
            }
        }
    }
    function closeUrgentPopup(restoreFocus) {
        if (!urgentPopupEl || urgentPopupEl.hidden) return;
        urgentPopupEl.classList.remove('is-open');
        document.body.classList.remove('urgent-notif-popup-open');
        urgentPopupItemId = '';
        window.setTimeout(function () {
            if (urgentPopupEl && !urgentPopupEl.classList.contains('is-open')) urgentPopupEl.hidden = true;
        }, 220);
        if (restoreFocus && urgentPopupPreviousFocus && typeof urgentPopupPreviousFocus.focus === 'function') {
            try { urgentPopupPreviousFocus.focus(); } catch (e) {}
        }
        urgentPopupPreviousFocus = null;
    }
    function openUrgentNotification() {
        var id = urgentPopupItemId;
        closeUrgentPopup(false);
        if (id) markUrgentDismissed(id);
        openPanel(id);
    }
    function scheduleUrgentPopupCheck() {
        if (!shouldOfferUrgentPopup()) return;
        window.setTimeout(function () {
            if (document.visibilityState === 'hidden') return;
            if (urgentPopupEl && !urgentPopupEl.hidden) return;
            if (!panel.hidden) return;
            var item = latestUrgentItem();
            if (item) showUrgentPopup(item);
        }, 900);
    }
    function scrollToFocusNotif() {
        if (!focusNotifId) return;
        var nodes = listEl.querySelectorAll('[data-notif-id]');
        for (var i = 0; i < nodes.length; i++) {
            if (nodes[i].getAttribute('data-notif-id') === focusNotifId) {
                try { nodes[i].scrollIntoView({ behavior: 'smooth', block: 'center' }); } catch (e) {
                    try { nodes[i].scrollIntoView(); } catch (_) {}
                }
                break;
            }
        }
    }

    function render() {
        listEl.textContent = '';
        if (!items.length) {
            var empty = document.createElement('li');
            empty.className = 'notif-empty';
            empty.textContent = 'Todavía no tienes notificaciones.';
            listEl.appendChild(empty);
            return;
        }
        items.forEach(function (item) {
            var href = safeHref(item.url);
            var row = document.createElement('li');
            var box = document.createElement(href ? 'a' : 'div');
            box.setAttribute('data-notif-id', item.id || '');
            box.className = 'notif-item lvl-' + item.level + ' st-' + statusOf(item) +
                (isRejectedItem(item) ? ' is-rejected' : '') +
                (isPlayerFixItem(item) ? ' is-player-fix' : '') +
                (focusNotifId && item.id === focusNotifId ? ' is-urgent-focus' : '') +
                (unreadIds[item.id] ? ' is-unread' : '');
            if (href) {
                box.href = href;
                if (/^https?:/i.test(href)) { box.target = '_blank'; box.rel = 'noopener noreferrer'; }
            }

            var icon = buildIcon(item);

            var text = document.createElement('span');
            text.className = 'notif-text';
            var title = document.createElement('p');
            title.className = 'notif-title';
            title.textContent = item.title;
            var body = document.createElement('p');
            body.className = 'notif-body';
            if (isIncompleteItem(item) && item.missing_amount) {
                body.className += ' notif-body-incomplete';
                var intro = document.createElement('span');
                intro.textContent = 'A tu orden #' + (item.order_number || '') + ' le faltan';
                var amount = document.createElement('strong');
                amount.className = 'notif-incomplete-amount';
                amount.textContent = 'Bs ' + item.missing_amount;
                var tail = document.createElement('span');
                tail.textContent = 'Toca aquí para subir el pago restante y completarla.';
                body.append(intro, amount, tail);
            } else if (isRejectedItem(item) && item.reject_reason) {
                body.className += ' notif-body-rejected';
                var introRejected = document.createElement('span');
                introRejected.textContent = 'Tu orden #' + (item.order_number || '') + ' no se pudo procesar.';
                var reasonBox = document.createElement('span');
                reasonBox.className = 'notif-reject-reason';
                var reasonLabel = document.createElement('span');
                reasonLabel.className = 'notif-reject-label';
                reasonLabel.textContent = 'Motivo del rechazo';
                var reasonText = document.createElement('strong');
                reasonText.className = 'notif-reject-text';
                reasonText.textContent = item.reject_reason;
                reasonBox.append(reasonLabel, reasonText);
                var tailRejected = document.createElement('span');
                tailRejected.textContent = 'Toca aquí para ver tu orden.';
                body.append(introRejected, reasonBox, tailRejected);
            } else {
                if (isPlayerFixItem(item)) body.className += ' notif-body-player-fix';
                body.textContent = item.body;
            }
            var time = document.createElement('p');
            time.className = 'notif-time';
            time.textContent = relativeTime(item.at);
            text.append(title, body, time);
            if (href) {
                // Se ve que se puede tocar: lleva a la orden (o a la página del aviso).
                var go = document.createElement('p');
                go.className = 'notif-go';
                go.textContent = item.action_label || (item.order_number ? 'Ver mi orden ›' : 'Ver más ›');
                text.appendChild(go);
            }

            box.append(icon, text);
            row.appendChild(box);
            listEl.appendChild(row);
        });
    }

    function unreadCount() {
        var seen = lastSeen();
        return items.filter(function (item) { return Date.parse(item.at) > seen; }).length;
    }

    function updateBadge() {
        var count = panel.hidden ? unreadCount() : 0;
        badge.hidden = count === 0;
        badge.textContent = count > 9 ? '9+' : String(count);
        bell.classList.toggle('has-unread', count > 0);
        bell.setAttribute('aria-label', count > 0 ? 'Notificaciones (' + count + ' nuevas)' : 'Notificaciones');
    }

    // ── abrir / cerrar ───────────────────────────────────────────────────────
    function openPanel(focusId) {
        focusNotifId = focusId || '';
        var seen = lastSeen();
        unreadIds = {};
        items.forEach(function (item) { if (Date.parse(item.at) > seen) unreadIds[item.id] = true; });
        render();
        panel.hidden = false;
        // Las pantallas que tapan el header (el chat de soporte en el teléfono) lo usan
        // para bajar de nivel y dejar ver el panel encima.
        document.body.classList.add('notif-open');
        bell.setAttribute('aria-expanded', 'true');
        if (focusNotifId) window.setTimeout(scrollToFocusNotif, 80);
        // Se marcan como leídas, pero esta vez siguen resaltadas para que se vea qué es nuevo.
        // Se guarda la hora del aviso más nuevo (del servidor), no la del reloj
        // del teléfono: un reloj adelantado ocultaría avisos nuevos.
        var newest = items.reduce(function (max, item) { return Math.max(max, Date.parse(item.at) || 0); }, 0);
        write(SEEN_KEY, newest || Date.now());
        updateBadge();
        load();
    }

    function closePanel(returnFocus) {
        if (panel.hidden) return;
        panel.hidden = true;
        document.body.classList.remove('notif-open');
        bell.setAttribute('aria-expanded', 'false');
        unreadIds = {};
        focusNotifId = '';
        updateBadge();
        if (returnFocus) bell.focus();
    }

    bell.addEventListener('click', function (event) {
        event.stopPropagation();
        if (panel.hidden) openPanel(); else closePanel(true);
    });
    if (closeBtn) closeBtn.addEventListener('click', function () { closePanel(true); });
    // Si el aviso lleva a la página en la que ya estás (por ejemplo tu orden),
    // recargarla parece que no pasó nada: se cierra el panel y se sube arriba.
    listEl.addEventListener('click', function (event) {
        var link = event.target.closest ? event.target.closest('a.notif-item') : null;
        if (!link) return;
        var target = new URL(link.href, window.location.href);
        if (target.origin === window.location.origin && target.pathname === window.location.pathname) {
            event.preventDefault();
            closePanel(false);
            if (target.hash) {
                var anchor = document.getElementById(target.hash.slice(1));
                if (anchor) {
                    try { window.history.replaceState(null, '', target.pathname + target.search + target.hash); } catch (e) {}
                    try { anchor.scrollIntoView({ behavior: 'smooth', block: 'start' }); } catch (e) { anchor.scrollIntoView(); }
                    return;
                }
            }
            window.scrollTo({ top: 0, behavior: 'smooth' });
        }
    });
    document.addEventListener('click', function (event) {
        if (!panel.hidden && !panel.contains(event.target) && !bell.contains(event.target)) closePanel(false);
    });
    document.addEventListener('keydown', function (event) {
        if (event.key === 'Escape') closePanel(true);
    });

    // ── carga ────────────────────────────────────────────────────────────────
    function load() {
        var orders = read(ORDERS_KEY);
        orders = Array.isArray(orders) ? orders.slice(-MAX_ORDERS) : [];
        // El chat de soporte de este navegador (su token está guardado desde que se abrió): sirve para avisar "Soporte te respondió".
        var supportToken = '';
        try { supportToken = window.localStorage.getItem('store:support-token') || ''; } catch (e) { /* sin almacenamiento */ }
        return window.fetch('/api/notificaciones', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ orders: orders, support_token: supportToken }),
            cache: 'no-store'
        }).then(function (response) {
            return response.ok ? response.json() : Promise.reject(new Error('http ' + response.status));
        }).then(function (data) {
            items = Array.isArray(data.items) ? data.items : [];
            if (!panel.hidden) render();
            updateBadge();
            if (!urgentPopupChecked) {
                urgentPopupChecked = true;
                scheduleUrgentPopupCheck();
            }
        }).catch(function () { /* sin red: se conserva lo último que se vio */ });
    }

    function startPolling() {
        if (pollTimer) return;
        pollTimer = window.setInterval(function () {
            if (document.visibilityState === 'visible') load();
        }, POLL_MS);
    }
    document.addEventListener('visibilitychange', function () {
        if (document.visibilityState === 'visible') load();
    });

    window.SiteNotifications = { registerOrder: registerOrder, refresh: load };
    load();
    startPolling();
})();
