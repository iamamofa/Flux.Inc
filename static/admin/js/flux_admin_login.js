(function () {
    'use strict';
    var password = document.getElementById('id_password');
    var toggle = document.querySelector('.password-toggle');
    var capsLock = document.querySelector('.caps-lock-note');
    if (password && toggle) {
        toggle.hidden = false;
        toggle.addEventListener('click', function () {
            var visible = password.type === 'password';
            password.type = visible ? 'text' : 'password';
            toggle.setAttribute('aria-pressed', String(visible));
            toggle.setAttribute('aria-label', visible ? 'Hide password' : 'Show password');
        });
        if (capsLock) {
            function updateCapsLock(event) {
                capsLock.hidden = !(event.getModifierState && event.getModifierState('CapsLock'));
            }
            password.addEventListener('keydown', updateCapsLock);
            password.addEventListener('keyup', updateCapsLock);
            password.addEventListener('blur', function () { capsLock.hidden = true; });
        }
    }
    ['username', 'password'].forEach(function (name) {
        var field = document.getElementById('id_' + name);
        var errors = document.getElementById(name + '-errors');
        if (field && errors) {
            field.setAttribute('aria-invalid', 'true');
            field.setAttribute('aria-describedby', errors.id);
        }
    });
    var summary = document.getElementById('login-errors');
    if (summary) summary.focus();
}());
