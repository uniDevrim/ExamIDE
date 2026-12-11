(() => {
    const fetch = window.fetch.bind(window);
    window.fetch = (resource, options = {}) => {
        const method = (options.method || 'GET').toUpperCase();
        const url = new URL(resource instanceof Request ? resource.url : resource, location.href);
        if (url.origin === location.origin && !['GET', 'HEAD', 'OPTIONS'].includes(method)) {
            const token = document.cookie.split('; ').find(cookie => cookie.startsWith('csrf_token='));
            if (token) {
                const headers = new Headers(options.headers || (resource instanceof Request ? resource.headers : {}));
                headers.set('X-CSRF-Token', token.slice('csrf_token='.length));
                return fetch(resource, { ...options, headers });
            }
        }
        return fetch(resource, options);
    };
})();
