include $(TOPDIR)/rules.mk

PKG_NAME:=clawwrt
# NOTE: Bump PKG_VERSION + PKG_HASH once upstream clawwrt release is tagged.
PKG_VERSION:=0.08.57
PKG_RELEASE:=1

PKG_SOURCE:=$(PKG_NAME)-$(PKG_VERSION).tar.gz
PKG_SOURCE_URL:=https://codeload.github.com/liudf0716/$(PKG_NAME)/tar.gz/$(PKG_VERSION)?
PKG_HASH:=c37de270f586827f7d71176211944db3f48dfc6bf5d848dfac6497ef05a3f4c7

PKG_MAINTAINER:=Dengfeng Liu <liudf0716@gmail.com>
PKG_LICENSE:=GPL-3.0-or-later
PKG_LICENSE_FILES:=LICENSE

PKG_BUILD_DEPENDS:=golang/host
PKG_BUILD_PARALLEL:=1
PKG_BUILD_FLAGS:=no-mips16

GO_PKG:=github.com/liudf0716/clawwrt
GO_PKG_BUILD_PKG:= \
  github.com/liudf0716/clawwrt/cmd/clawwrt \
  github.com/liudf0716/clawwrt/cmd/clawwrt-cli
GO_PKG_LDFLAGS_X:=github.com/liudf0716/clawwrt/internal/version.Version=$(PKG_VERSION)
GO_PKG_LDFLAGS:=-s -w

include $(INCLUDE_DIR)/package.mk
include ../../lang/golang/golang-package.mk

define Package/clawwrt
  SECTION:=net
  CATEGORY:=Network
  SUBMENU:=Remote Management
  TITLE:=ClawWRT - OpenWrt Remote Management Agent
  URL:=https://github.com/liudf0716/clawwrt
  DEPENDS:=$(GO_ARCH_DEPENDS) +ca-bundle
endef

define Package/clawwrt/description
  ClawWRT is a lightweight remote management agent for OpenWrt routers.
  It connects to OpenClaw platform via WebSocket for full router management
  including system info, firmware upgrade, WiFi, VPN, BPF flow control,
  and trusted domain/MAC management.
endef

define Package/clawwrt/conffiles
/etc/config/clawwrt
endef

define Package/clawwrt/install
	$(call GoPackage/Package/Install/Bin,$(1))
	$(INSTALL_DIR) $(1)/etc/init.d
	$(INSTALL_BIN) ./files/clawwrt.init $(1)/etc/init.d/clawwrt
	$(INSTALL_DIR) $(1)/etc/config
	$(INSTALL_CONF) ./files/clawwrt.conf $(1)/etc/config/clawwrt
	$(INSTALL_DIR) $(1)/etc/hotplug.d/dhcp
	$(INSTALL_BIN) ./files/clawwrt.dhcp.hotplug $(1)/etc/hotplug.d/dhcp/99-clawwrt
	$(INSTALL_DIR) $(1)/etc/hotplug.d/net
	$(INSTALL_BIN) ./files/clawwrt.net.hotplug $(1)/etc/hotplug.d/net/99-clawwrt
	$(INSTALL_DIR) $(1)/etc/hotplug.d/usb
	$(INSTALL_BIN) ./files/clawwrt.usb.hotplug $(1)/etc/hotplug.d/usb/99-clawwrt
	$(INSTALL_DIR) $(1)/etc/uci-defaults
	$(INSTALL_BIN) ./files/clawwrt.defaults $(1)/etc/uci-defaults/99_clawwrt
endef

$(eval $(call GoBinPackage,clawwrt))
$(eval $(call BuildPackage,clawwrt))
