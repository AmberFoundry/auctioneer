import {$, h} from './common.js?v=20270102-3';
import {token} from './token.js?v=20270102-3';

// Возвращаемся туда, откуда пришли: на доску или в карточку
$('back').addEventListener('click', (e) => {
  if (document.referrer && new URL(document.referrer).origin === location.origin && history.length > 1) { e.preventDefault(); history.back(); }
});

function render(error) {
  const secret = h('input', {type: 'password', autocomplete: 'off', placeholder: 'github_pat_…', 'aria-label': 'Токен GitHub'});
  const save = (e) => { e.preventDefault(); const v = secret.value.trim(); secret.value = ''; if (v) render(token.set(v) ? '' : 'Браузер не дал сохранить токен.'); };
  $('token').replaceChildren(h('h2', null, 'Токен GitHub'),
    ...(token.get()
      ? [h('p', {class: 'note'}, 'Токен сохранён в этом браузере, решения по лотам можно менять в карточках.'), h('div', {class: 'actions'}, h('button', {type: 'button', onclick: () => { token.del(); render(); }}, 'Удалить токен'))]
      : [h('p', {class: 'note'}, 'Нужен, чтобы менять решения по лотам. Без него сайт работает только на просмотр.'), h('form', {class: 'actions', onsubmit: save}, secret, h('button', {type: 'submit', class: 'primary'}, 'Сохранить'))]),
    h('p', {class: 'muted note'}, 'Подходит fine-grained токен владельца репозитория: ресурс AmberFoundry, только репозиторий auctioneer, право Actions: Read and write. Он хранится лишь в этом браузере и отправляется только на api.github.com. ', h('a', {href: 'https://github.com/settings/personal-access-tokens/new', target: '_blank', rel: 'noopener noreferrer'}, 'Создать токен')),
    error ? h('p', {class: 'status bad', role: 'alert'}, error) : '');
}
render();
