// Transport explicit context through standard admin navigation; missing context fails closed.
const tenant = document.currentScript?.dataset.tenant;
if (tenant) {
  for (const link of document.querySelectorAll('a[href]')) {
    const url = new URL(link.href, location.href);
    if (url.origin === location.origin && url.pathname.startsWith('/admin/')) {
      url.searchParams.set('tenant', tenant);
      link.href = url.href;
    }
  }
  for (const form of document.forms) {
    if (form.closest('.tenant-bar')) continue;
    const name = form.method.toLowerCase() === 'post' ? '_tenant' : 'tenant';
    if (!form.elements.namedItem(name)) {
      const input = document.createElement('input');
      input.type = 'hidden'; input.name = name; input.value = tenant;
      form.appendChild(input);
    }
  }
}
