# SPDX-License-Identifier: GPL-3.0-or-later
# OpenWrt package for the controller firmware; built with the OpenWrt SDK in
# the Dockerfile's firmware-packages stage.
include $(TOPDIR)/rules.mk

PKG_NAME:=apctl-dhcpsnoop
PKG_VERSION:=1.0.0
PKG_RELEASE:=1
PKG_LICENSE:=GPL-3.0-or-later

include $(INCLUDE_DIR)/package.mk

define Package/apctl-dhcpsnoop
  SECTION:=net
  CATEGORY:=Network
  TITLE:=DHCP snooping for apcontroller client names and addresses
  DEPENDS:=
endef

define Package/apctl-dhcpsnoop/description
  Watches DHCP traffic on the access point's wireless interfaces and keeps a
  MAC to IPv4 address and host name table for the apcontroller agent.
endef

define Build/Prepare
	mkdir -p $(PKG_BUILD_DIR)
	$(CP) ./src/* $(PKG_BUILD_DIR)/
endef

define Build/Compile
	$(MAKE) -C $(PKG_BUILD_DIR) \
		CC="$(TARGET_CC)" \
		CFLAGS="$(TARGET_CFLAGS)" \
		CPPFLAGS="$(TARGET_CPPFLAGS)" \
		LDFLAGS="$(TARGET_LDFLAGS)"
endef

define Package/apctl-dhcpsnoop/install
	$(INSTALL_DIR) $(1)/usr/sbin $(1)/etc/init.d
	$(INSTALL_BIN) $(PKG_BUILD_DIR)/apctl-dhcpsnoop $(1)/usr/sbin/
	$(INSTALL_BIN) ./files/apctl-dhcpsnoop.init $(1)/etc/init.d/apctl-dhcpsnoop
endef

$(eval $(call BuildPackage,apctl-dhcpsnoop))
