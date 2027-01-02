# Build locally with makepkg -si from the repository root.
pkgname=wranglr
pkgver=0.2.0
pkgrel=1
pkgdesc='One terminal conversation per project for orchestrating CLI agents'
arch=('x86_64' 'aarch64')
url='https://github.com/WinnieTheOof/wranglr'
depends=('glibc' 'glib2' 'json-c' 'ncurses' 'python>=3.11')
makedepends=('pkgconf')
optdepends=(
    'git: isolate workers in separate worktrees and inspect project diffs'
    'neovim: open /nvim project diffs in a read-only viewer'
)
# Keep the appended Python zipapp intact after stripping build/wranglr.elf.
options=('!strip' '!debug')

build() {
    make -C "$startdir" -B STRIP_ELF=1 build/wranglr
}

check() {
    make -C "$startdir" test
}

package() {
    make -C "$startdir" DESTDIR="$pkgdir" PREFIX=/usr install
}
