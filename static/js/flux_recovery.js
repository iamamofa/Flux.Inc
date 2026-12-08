(function () {
    'use strict';
    document.querySelectorAll('[data-password-toggle]').forEach(function (toggle) {
        var field = document.getElementById(toggle.dataset.passwordToggle);
        if (!field) return;
        var originalLabel = toggle.getAttribute('aria-label');
        toggle.hidden = false;
        toggle.addEventListener('click', function () {
            var visible = field.type === 'password';
            field.type = visible ? 'text' : 'password';
            toggle.setAttribute('aria-pressed', String(visible));
            toggle.setAttribute('aria-label', visible ? originalLabel.replace('Show ', 'Hide ') : originalLabel);
        });
    });
    document.querySelectorAll('.recovery-form input[id]').forEach(function (field) {
        var describedBy = (field.getAttribute('aria-describedby') || '').split(' ').filter(Boolean);
        ['help', 'errors'].forEach(function (suffix) {
            var note = document.getElementById(field.id + '-' + suffix);
            if (note) {
                describedBy.push(note.id);
                if (suffix === 'errors') field.setAttribute('aria-invalid', 'true');
            }
        });
        if (describedBy.length) field.setAttribute('aria-describedby', describedBy.join(' '));
    });
    var errors = document.getElementById('recovery-errors');
    if (errors) errors.focus();
}());
