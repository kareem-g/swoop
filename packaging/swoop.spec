Name:           swoop
Version:        0.2.0
Release:        1%{?dist}
Summary:        Talk, it clicks. Linux voice+screen agent
BuildArch:      noarch
Requires:       python3 >= 3.11
Recommends:     python3-gobject, gtk4, libadwaita, at-spi2-core,
                xdg-desktop-portal, libsecret

%description
Voice/text in, continuous screen frames to a planner model, streamed
one-command-per-line execution under a safety gate. Dry-run default.

%prep
# Build from a checkout: rpmbuild -bb packaging/swoop.spec with the
# source tree as the build root contents (see packaging/build-rpm.sh).

%install
mkdir -p %{buildroot}%{_libdir}/swoop %{buildroot}%{_bindir} \
    %{buildroot}%{_datadir}/applications \
    %{buildroot}%{_datadir}/icons/hicolor/512x512/apps
cp -R swoop assets %{buildroot}%{_libdir}/swoop/
cat > %{buildroot}%{_bindir}/swoop <<'EOF'
#!/bin/sh
PYTHONPATH="%{_libdir}/swoop${PYTHONPATH:+:$PYTHONPATH}" exec python3 -m swoop "$@"
EOF
chmod 755 %{buildroot}%{_bindir}/swoop
cp packaging/si.minicode.swoop.desktop \
    %{buildroot}%{_datadir}/applications/swoop.desktop
sed -i 's/^Icon=.*/Icon=swoop/' \
    %{buildroot}%{_datadir}/applications/swoop.desktop
cp assets/icon.png \
    %{buildroot}%{_datadir}/icons/hicolor/512x512/apps/swoop.png

%files
%{_bindir}/swoop
%{_libdir}/swoop
%{_datadir}/applications/swoop.desktop
%{_datadir}/icons/hicolor/512x512/apps/swoop.png

%changelog
* Tue Dec 15 2026 Swoop contributors - 0.1.0-1
- First package.
