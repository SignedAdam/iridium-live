APP := .build/Iridium Live.app
BINARY := $(APP)/Contents/MacOS/Iridium Live
STAMP := .build/.app
SOURCES := $(wildcard Sources/*.swift) $(wildcard Packages/ModelCatalog/Sources/*/*.swift)
ENGINE := live.py segmenter.py asr.py cleanup.py takes.py downloads.py remote.py realtime.py bridge.py transcribe.py tinyasr.py
FONT := fonts/TikTokSans.ttf
BRANDS := $(wildcard Packages/ModelCatalog/Brands/*)
SOUNDS := $(wildcard Resources/Sounds/*.wav)
CERT := Iridium Live Dev
# LSMinimumSystemVersion; swiftc's own default follows the kernel and can name a macOS that does not exist yet
TARGET := arm64-apple-macos26.0

MKDIR := Packages/MeetingKit
MKSOURCES := $(wildcard $(MKDIR)/Sources/MeetingKit/*/*.swift) $(wildcard $(MKDIR)/Sources/AudioGuard/*.m) \
  $(wildcard $(MKDIR)/Sources/AudioGuard/include/*.h) $(MKDIR)/Package.swift
MKLIB := $(MKDIR)/.build/release/libMeetingKit.a
# Modules/ is where SwiftPM's native build system puts them; swiftbuild, the default from Swift 6.4, leaves them in release/
MKFLAGS := -I $(MKDIR)/.build/release/Modules -I $(MKDIR)/.build/release \
  -Xcc -fmodule-map-file=$(MKDIR)/.build/checkouts/FluidAudio/Sources/FastClusterWrapper/include/module.modulemap \
  -Xcc -fmodule-map-file=$(MKDIR)/.build/checkouts/FluidAudio/Sources/MachTaskSelfWrapper/include/module.modulemap \
  -L $(MKDIR)/.build/release -lMeetingKit -lc++

# without its models/ folder, which is 1.3 GB: the app downloads the pack it needs
TINYASR := .build/tinyasr-c2e03f26442ab2e4b9e14c3919a85eede2f86d84
TINYLIB := $(TINYASR)/target/release/libtinyasr.dylib

FOUND := $(shell security find-identity -v -p codesigning 2>/dev/null | sed -n 's/.*"\(.*\)".*/\1/p' | grep -x "$(CERT)" | sed -n 1p)
SIGN := $(if $(FOUND),$(FOUND),-)
VERSION := $(shell /usr/libexec/PlistBuddy -c 'Print :CFBundleShortVersionString' Resources/Info.plist)
FLUID := $(MKDIR)/.build/checkouts/FluidAudio

app: $(STAMP)

$(STAMP): $(SOURCES) $(MKLIB) $(TINYLIB) Resources/Info.plist Resources/AppIcon.icns $(ENGINE) $(FONT) $(BRANDS) $(SOUNDS)
	@rm -rf "$(APP)" && mkdir -p "$(APP)/Contents/MacOS" $(foreach d,Sounds Licenses,"$(APP)/Contents/Resources/$(d)")
	swiftc -O -swift-version 6 -target $(TARGET) $(SOURCES) $(MKFLAGS) -o "$(BINARY)"
	@cp Resources/Info.plist "$(APP)/Contents/Info.plist"
	@printf 'APPL????' > "$(APP)/Contents/PkgInfo"
	@cp Resources/AppIcon.icns $(ENGINE) $(FONT) $(TINYLIB) "$(APP)/Contents/Resources/"
	@cp -R Packages/ModelCatalog/Brands "$(APP)/Contents/Resources/Brands"
	@cp $(SOUNDS) "$(APP)/Contents/Resources/Sounds/"
	@cp LICENSE "$(APP)/Contents/Resources/Licenses/Iridium Live.txt"
	@cp fonts/OFL.txt "$(APP)/Contents/Resources/Licenses/TikTok Sans.txt"
	@cp $(TINYASR)/LICENSE "$(APP)/Contents/Resources/Licenses/TinyASR.txt"
	@cp $(FLUID)/LICENSE "$(APP)/Contents/Resources/Licenses/FluidAudio.txt"
	@cp -R $(FLUID)/ThirdPartyLicenses "$(APP)/Contents/Resources/Licenses/FluidAudio third party"
	@codesign --force --sign "$(SIGN)" "$(APP)/Contents/Resources/libtinyasr.dylib"
	@codesign --force --sign "$(SIGN)" --identifier com.albastov.iridium-live "$(APP)"
	@touch $@

$(MKLIB): $(MKSOURCES)
	swift build -c release --package-path $(MKDIR) --product MeetingKit

$(TINYLIB):
	@command -v cargo >/dev/null || { echo "TinyASR needs Rust: brew install rust, or https://rustup.rs"; exit 1; }
	rm -rf $(TINYASR)
	git clone --quiet --filter=blob:none --no-checkout https://github.com/dkaraush/tinyasr $(TINYASR)
	git -C $(TINYASR) sparse-checkout set src include
	git -C $(TINYASR) checkout --quiet $(patsubst .build/tinyasr-%,%,$(TINYASR))
	cargo rustc --quiet --release --features c-api --crate-type cdylib --manifest-path $(TINYASR)/Cargo.toml

.PHONY: app run check sealed install dist icon cert clean test

# a script run straight from the bundle leaves __pycache__ there, which breaks the signature
sealed: $(STAMP)
	@find "$(APP)" -name __pycache__ -prune -exec rm -rf {} +
	@codesign --verify --strict "$(APP)"

dist: sealed
	@mkdir -p dist && rm -f dist/Iridium-Live-$(VERSION).zip
	ditto -c -k --sequesterRsrc --keepParent "$(APP)" dist/Iridium-Live-$(VERSION).zip
	@shasum -a 256 dist/Iridium-Live-$(VERSION).zip

run: $(STAMP)
	"$(BINARY)" $(if $(WAV),--wav "$(WAV)")

check: $(STAMP)
	@"$(BINARY)" --check

test:
	uv run --quiet --python 3.12 --with numpy --with websockets==17.4 python -m unittest discover -s tests

install: sealed
	rm -rf "/Applications/Iridium Live.app"
	cp -R "$(APP)" /Applications/
	@codesign -dv "/Applications/Iridium Live.app"

icon:
	swiftc -O -swift-version 6 Resources/icon.swift -o .build/icon && .build/icon Resources

cert:
	@openssl req -x509 -newkey rsa:2048 -nodes -days 3650 -keyout /tmp/iridium-cert.key -out /tmp/iridium-cert.pem \
	  -subj "/CN=$(CERT)" -addext "basicConstraints=critical,CA:true" -addext "keyUsage=critical,digitalSignature" \
	  -addext "extendedKeyUsage=critical,codeSigning" 2>/dev/null
	@openssl pkcs12 -export -legacy -name "$(CERT)" -inkey /tmp/iridium-cert.key -in /tmp/iridium-cert.pem \
	  -out /tmp/iridium-cert.p12 -passout pass:iridium
	security import /tmp/iridium-cert.p12 -k "$$HOME/Library/Keychains/login.keychain-db" -P iridium \
	  -T /usr/bin/codesign -A
	security add-trusted-cert -r trustRoot -p codeSign -k "$$HOME/Library/Keychains/login.keychain-db" /tmp/iridium-cert.pem
	-security set-key-partition-list -S apple-tool:,apple:,codesign: -s -l "$(CERT)" \
	  "$$HOME/Library/Keychains/login.keychain-db"
	@rm -f /tmp/iridium-cert.key /tmp/iridium-cert.pem /tmp/iridium-cert.p12
	@security find-identity -v -p codesigning
	@echo "Rebuild once (make) so the app carries the new identity; macOS asks for its grants one last time."

clean:
	rm -rf .build

