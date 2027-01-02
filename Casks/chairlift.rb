cask "chairlift" do
  arch arm: "arm64", intel: "amd64"
  os linux: "linux"

  version "0.25.0"
  sha256 arm64_linux:  "9606a8c45b6d90fbc5021fb440657a49453555d22dd7ef5938f332513c2de922",
         x86_64_linux: "70c21cb0ec1cea740ef67d66375c87cc5be2f5a093a1bbe5a739ffacff04f04e"

  url "https://github.com/frostyard/chairlift/releases/download/v#{version}/chairlift_#{version}_linux_#{arch}.tar.gz"
  name "Snow Manager"
  name "ChairLift"
  desc "System management tool for bootc-based installations"
  homepage "https://github.com/frostyard/chairlift"

  livecheck do
    url :url
    strategy :github_latest
  end

  binary "chairlift"
  binary "data/chairlift-wrapper.sh", target: "chairlift-wrapper"
  artifact "data/org.frostyard.ChairLift.desktop",
           target: "#{Dir.home}/.local/share/applications/org.frostyard.ChairLift.desktop"
  artifact "data/icons/hicolor/scalable/apps/org.frostyard.ChairLift.svg",
           target: "#{Dir.home}/.local/share/icons/hicolor/scalable/apps/org.frostyard.ChairLift.svg"
  artifact "data/icons/hicolor/symbolic/apps/org.frostyard.ChairLift-symbolic.svg",
           target: "#{Dir.home}/.local/share/icons/hicolor/symbolic/apps/org.frostyard.ChairLift-symbolic.svg"

  preflight_steps do
    mkdir_p ".local/share/applications", base: :home
    mkdir_p ".local/share/icons/hicolor/scalable/apps", base: :home
    mkdir_p ".local/share/icons/hicolor/symbolic/apps", base: :home

    # Point the desktop entry and actions at the brew-managed wrapper
    # without replacing their arguments.
    inreplace "data/org.frostyard.ChairLift.desktop",
              /^Exec=chairlift-wrapper(?=[ \t]|$)/,
              "Exec={{HOMEBREW_PREFIX}}/bin/chairlift-wrapper"
  end
end
