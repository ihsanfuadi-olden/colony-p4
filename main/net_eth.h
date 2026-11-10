#pragma once

#include <stdbool.h>
#include "esp_err.h"
#include "esp_netif.h"

/*
 * Ethernet bring-up for the Waveshare ESP32-P4-ETH (internal EMAC + IP101).
 * DHCP (from the server) with RFC 3927 link-local fallback: without a DHCP server the
 * device self-assigns 169.254.x.y derived from its MAC, with conflict detection, and keeps
 * asking for a lease. Each device gets its own address, so 96 domes booting while the
 * server is down do not collide. The device is also reachable as <uid>.local (mDNS).
 */

esp_err_t net_eth_start(void);

/* Blocks until an address is assigned (DHCP or link-local). */
bool net_eth_wait_ip(uint32_t timeout_ms);

esp_netif_t *net_eth_netif(void);

/* "aa:bb:cc:dd:ee:ff" */
void net_eth_mac_str(char *out, size_t len);

/* Advertises <hostname>.local and an _http._tcp service (Pi domes used avahi the same way). */
esp_err_t net_eth_mdns_start(const char *hostname, const char *fw_version);
