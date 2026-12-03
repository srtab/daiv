(function() {
    var CONTAINER_CLS = 'fixed inset-x-4 top-4 z-50 flex flex-col items-center gap-2 sm:inset-x-auto sm:top-5 sm:right-5 sm:items-end';
    var LEVELS = ['error', 'success', 'warning', 'info'];
    var BASE_CLS = 'animate-fade-up toast';

    function dismissEl(el) {
        el.style.transition = 'opacity 0.3s, transform 0.3s';
        el.style.opacity = '0';
        el.style.transform = 'translateY(-8px)';
        setTimeout(function() { el.remove(); }, 300);
    }

    function getContainer() {
        var c = document.getElementById('messages');
        if (!c) {
            c = document.createElement('div');
            c.id = 'messages';
            c.className = CONTAINER_CLS;
            document.body.appendChild(c);
        }
        return c;
    }

    window.showToast = function(message, level) {
        var el = document.createElement('div');
        el.className = BASE_CLS + (LEVELS.indexOf(level) >= 0 ? ' toast--' + level : '');
        el.textContent = message;
        getContainer().appendChild(el);
        setTimeout(function() { dismissEl(el); }, 5000);
    };

    window.dismissToasts = function() {
        document.querySelectorAll('#messages > div').forEach(function(el, i) {
            setTimeout(function() { dismissEl(el); }, i * 100);
        });
    };
})();
