class AgyBridge < Formula
  desc "Zero-dependency Go CLI & MCP bridge to Web Gemini and local LLMs"
  homepage "https://github.com/tomato991/agy-gemini-bridge"
  license "MIT"
  version "4.0.0-alpha2"

  on_macos do
    on_arm do
      url "https://github.com/tomato991/agy-gemini-bridge/releases/download/v4.0.0-alpha2/agy-bridge-darwin-arm64.tar.gz"
      sha256 "REPLACE_WITH_DARWIN_ARM64_SHA256"
    end
    on_intel do
      url "https://github.com/tomato991/agy-gemini-bridge/releases/download/v4.0.0-alpha2/agy-bridge-darwin-amd64.tar.gz"
      sha256 "REPLACE_WITH_DARWIN_AMD64_SHA256"
    end
  end

  on_linux do
    on_arm do
      url "https://github.com/tomato991/agy-gemini-bridge/releases/download/v4.0.0-alpha2/agy-bridge-linux-arm64.tar.gz"
      sha256 "REPLACE_WITH_LINUX_ARM64_SHA256"
    end
    on_intel do
      url "https://github.com/tomato991/agy-gemini-bridge/releases/download/v4.0.0-alpha2/agy-bridge-linux-amd64.tar.gz"
      sha256 "REPLACE_WITH_LINUX_AMD64_SHA256"
    end
  end

  def install
    bin.install "agy-bridge"
  end

  test do
    ver = shell_output("#{bin}/agy-bridge version --json")
    assert_match "go-phase2", ver
    prev = shell_output("#{bin}/agy-bridge run --preview --native 'hello sk-secret123'")
    assert_match "[REDACTED]", prev
    assert_match '"dispatched":false', prev
  end
end
