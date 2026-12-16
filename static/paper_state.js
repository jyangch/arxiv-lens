// Mirror starred / Obsidian paper state between localStorage and the server.
(function() {
    var PREFIX = 'arxiv-report:';
    var MIGRATED_KEY = 'arxiv-report-sync:migrated';
    var CAN_WRITE = window.__ARXIV_CAN_WRITE__ !== false;
    var ENDPOINT = '/api/paper-state';
    var OBSIDIAN_SAVED_ENDPOINT = '/api/obsidian/saved';

    var storage;
    try {
        storage = window.localStorage;
    } catch (_err) {
        return;
    }
    var proto = Object.getPrototypeOf(storage);
    var rawSetItem = proto.setItem;
    var rawRemoveItem = proto.removeItem;

    function kindOf(key) {
        return key.slice(key.lastIndexOf(':') + 1);
    }

    function baseOf(key) {
        return key.slice(0, key.lastIndexOf(':'));
    }

    function isFlagKey(key) {
        var kind = kindOf(key);
        return key.indexOf(PREFIX) === 0
            && (kind === 'starred' || kind === 'obsidian' || kind === 'crafted');
    }

    function isFlagged(base) {
        return storage.getItem(base + ':starred') === '1'
            || storage.getItem(base + ':obsidian') === '1'
            || storage.getItem(base + ':crafted') === '1';
    }

    function post(setItems, removeKeys) {
        fetch(ENDPOINT, {
            method: 'POST',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({set: setItems, remove: removeKeys}),
            keepalive: true
        }).catch(function(err) {
            console.warn('paper state sync failed', err);
        });
    }

    function fetchJson(url) {
        if (typeof fetch !== 'function') {
            return Promise.reject(new Error('fetch unavailable'));
        }
        return fetch(url, { cache: 'no-store' }).then(function(resp) {
            if (!resp.ok) throw new Error('HTTP ' + resp.status);
            return resp.json();
        });
    }

    function localKeys() {
        var keys = [];
        for (var i = 0; i < storage.length; i += 1) {
            var key = storage.key(i);
            if (key && key.indexOf(PREFIX) === 0) keys.push(key);
        }
        return keys;
    }

    window.__OBSIDIAN_SAVED_IDS__ = [];

    function notifySyncReady() {
        try {
            if (typeof document !== 'undefined' && document.dispatchEvent) {
                document.dispatchEvent(new CustomEvent('paper-state-change'));
            }
        } catch (_err) {}
    }

    if (CAN_WRITE) {
        Promise.all([
            fetchJson(ENDPOINT).catch(function(err) {
                console.warn('paper state pull failed; using browser state only', err);
                return null;
            }),
            fetchJson(OBSIDIAN_SAVED_ENDPOINT).catch(function(err) {
                console.warn('obsidian saved-id pull failed', err);
                return null;
            })
        ]).then(function(results) {
            var serverState = results[0];
            var savedPayload = results[1];
            if (savedPayload && Array.isArray(savedPayload.arxiv_ids)) {
                window.__OBSIDIAN_SAVED_IDS__ = savedPayload.arxiv_ids;
            }
            if (serverState) {
                var migrated = storage.getItem(MIGRATED_KEY) === '1';
                var upload = {};
                localKeys().forEach(function(key) {
                    if (!isFlagKey(key) || Object.prototype.hasOwnProperty.call(serverState, key)) return;
                    if (!migrated && storage.getItem(key) === '1') {
                        upload[key] = '1';
                        var paper = storage.getItem(baseOf(key) + ':paper');
                        if (paper) upload[baseOf(key) + ':paper'] = paper;
                    } else {
                        rawRemoveItem.call(storage, key);
                    }
                });
                Object.keys(serverState).forEach(function(key) {
                    rawSetItem.call(storage, key, serverState[key]);
                });
                if (Object.keys(upload).length) post(upload, []);
                rawSetItem.call(storage, MIGRATED_KEY, '1');
            }
            notifySyncReady();
        });
    }

    proto.setItem = function(key, value) {
        rawSetItem.call(this, key, value);
        if (!CAN_WRITE || this !== storage || typeof key !== 'string' || key.indexOf(PREFIX) !== 0) return;
        var items = {};
        if (isFlagKey(key)) {
            if (String(value) !== '1') {
                post({}, [key]);
                return;
            }
            items[key] = '1';
            var paper = storage.getItem(baseOf(key) + ':paper');
            if (paper) items[baseOf(key) + ':paper'] = paper;
            post(items, []);
        } else if (kindOf(key) === 'paper' && isFlagged(baseOf(key))) {
            items[key] = String(value);
            post(items, []);
        }
    };

    proto.removeItem = function(key) {
        rawRemoveItem.call(this, key);
        if (CAN_WRITE && this === storage && typeof key === 'string' && isFlagKey(key)) post({}, [key]);
    };
})();
