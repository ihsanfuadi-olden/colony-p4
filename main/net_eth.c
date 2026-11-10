#include "net_eth.h"

#include <stdio.h>
#include <string.h>
#include "esp_check.h"
#include "esp_eth.h"
#include "esp_event.h"
#include "esp_log.h"
#include "freertos/FreeRTOS.h"
#include "freertos/event_groups.h"
#include "freertos/task.h"
#include "lwip/ip4_addr.h"
#include "mdns.h"

/* Waveshare ESP32-P4-ETH: IP101 PHY at address 1, reset on GPIO51.
 * MDC/MDIO (31/52) and the RMII clock input (GPIO50) match the IDF P4 defaults. */
#define ETH_PHY_ADDR         1
#define ETH_PHY_RST_GPIO     51
#define LINK_LOCAL_WAIT_S    60

#define BIT_LINK_UP          BIT0
#define BIT_GOT_IP           BIT1

static const char *TAG = "net_eth";

static esp_eth_handle_t s_eth;
static esp_netif_t *s_netif;
static EventGroupHandle_t s_events;
static uint8_t s_mac[6];
static volatile bool s_mdns_on;

static void link_local_watch_task(void *arg);

static void on_eth_event(void *arg, esp_event_base_t base, int32_t id, void *data)
{
    switch (id) {
    case ETHERNET_EVENT_CONNECTED:
        ESP_LOGI(TAG, "link up");
        xEventGroupSetBits(s_events, BIT_LINK_UP);
        /* After a cable swap or switch reboot: watch for the address again and re-announce mDNS. */
        xTaskCreate(link_local_watch_task, "ll_watch", 3072, NULL, 5, NULL);
        break;
    case ETHERNET_EVENT_DISCONNECTED:
        ESP_LOGW(TAG, "link down");
        xEventGroupClearBits(s_events, BIT_LINK_UP | BIT_GOT_IP);
        break;
    default:
        break;
    }
}

static void on_got_ip(void *arg, esp_event_base_t base, int32_t id, void *data)
{
    ip_event_got_ip_t *ev = (ip_event_got_ip_t *)data;
    bool link_local = (ev->ip_info.ip.addr & 0xffff) == 0xfea9;    /* 169.254.0.0/16, network byte order */
    ESP_LOGI(TAG, "%s address " IPSTR " gw " IPSTR, link_local ? "link-local" : "DHCP", IP2STR(&ev->ip_info.ip), IP2STR(&ev->ip_info.gw));
    xEventGroupSetBits(s_events, BIT_GOT_IP);
}

static void mdns_announce(void)
{
    if (s_mdns_on) {
        mdns_netif_action(s_netif, MDNS_EVENT_ENABLE_IP4 | MDNS_EVENT_ANNOUNCE_IP4);
    }
}

/* lwIP AutoIP assigns the link-local address without an IP_EVENT, so watch for it here.
 * DHCP keeps running underneath and replaces it when a server answers. Runs on every link up. */
static void link_local_watch_task(void *arg)
{
    for (int i = 0; i < LINK_LOCAL_WAIT_S; i++) {
        if (!(xEventGroupGetBits(s_events) & BIT_LINK_UP)) {
            break;      /* link dropped again; the next link up starts a new watch */
        }
        if (xEventGroupGetBits(s_events) & BIT_GOT_IP) {
            mdns_announce();
            break;
        }
        esp_netif_ip_info_t ip;
        if (esp_netif_get_ip_info(s_netif, &ip) == ESP_OK && ip.ip.addr != 0) {
            ESP_LOGW(TAG, "no DHCP lease yet, link-local address " IPSTR " (DHCP keeps trying)", IP2STR(&ip.ip));
            xEventGroupSetBits(s_events, BIT_GOT_IP);
            mdns_announce();
            break;
        }
        vTaskDelay(pdMS_TO_TICKS(1000));
    }
    vTaskDelete(NULL);
}

esp_err_t net_eth_start(void)
{
    s_events = xEventGroupCreate();
    ESP_RETURN_ON_FALSE(s_events, ESP_ERR_NO_MEM, TAG, "event group");

    eth_mac_config_t mac_cfg = ETH_MAC_DEFAULT_CONFIG();
    eth_esp32_emac_config_t emac_cfg = ETH_ESP32_EMAC_DEFAULT_CONFIG();
    esp_eth_mac_t *mac = esp_eth_mac_new_esp32(&emac_cfg, &mac_cfg);
    ESP_RETURN_ON_FALSE(mac, ESP_FAIL, TAG, "EMAC init failed");

    eth_phy_config_t phy_cfg = ETH_PHY_DEFAULT_CONFIG();
    phy_cfg.phy_addr = ETH_PHY_ADDR;
    phy_cfg.reset_gpio_num = ETH_PHY_RST_GPIO;
    esp_eth_phy_t *phy = esp_eth_phy_new_ip101(&phy_cfg);
    ESP_RETURN_ON_FALSE(phy, ESP_FAIL, TAG, "IP101 init failed");

    esp_eth_config_t eth_cfg = ETH_DEFAULT_CONFIG(mac, phy);
    ESP_RETURN_ON_ERROR(esp_eth_driver_install(&eth_cfg, &s_eth), TAG, "driver install");
    esp_eth_ioctl(s_eth, ETH_CMD_G_MAC_ADDR, s_mac);

    esp_netif_config_t netif_cfg = ESP_NETIF_DEFAULT_ETH();
    s_netif = esp_netif_new(&netif_cfg);
    ESP_RETURN_ON_FALSE(s_netif, ESP_FAIL, TAG, "netif");
    ESP_RETURN_ON_ERROR(esp_netif_attach(s_netif, esp_eth_new_netif_glue(s_eth)), TAG, "netif attach");

    ESP_RETURN_ON_ERROR(esp_event_handler_register(ETH_EVENT, ESP_EVENT_ANY_ID, on_eth_event, NULL), TAG, "eth evt");
    ESP_RETURN_ON_ERROR(esp_event_handler_register(IP_EVENT, IP_EVENT_ETH_GOT_IP, on_got_ip, NULL), TAG, "ip evt");

    ESP_RETURN_ON_ERROR(esp_eth_start(s_eth), TAG, "eth start");

    char mac_str[18];
    net_eth_mac_str(mac_str, sizeof(mac_str));
    ESP_LOGI(TAG, "Ethernet started, MAC %s", mac_str);
    return ESP_OK;
}

bool net_eth_wait_ip(uint32_t timeout_ms)
{
    EventBits_t bits = xEventGroupWaitBits(s_events, BIT_GOT_IP, pdFALSE, pdTRUE, pdMS_TO_TICKS(timeout_ms));
    return bits & BIT_GOT_IP;
}

esp_netif_t *net_eth_netif(void)
{
    return s_netif;
}

void net_eth_mac_str(char *out, size_t len)
{
    snprintf(out, len, "%02x:%02x:%02x:%02x:%02x:%02x",
             s_mac[0], s_mac[1], s_mac[2], s_mac[3], s_mac[4], s_mac[5]);
}

esp_err_t net_eth_mdns_start(const char *hostname, const char *fw_version)
{
    ESP_RETURN_ON_ERROR(mdns_init(), TAG, "mdns init");
    ESP_RETURN_ON_ERROR(mdns_hostname_set(hostname), TAG, "mdns hostname");
    mdns_instance_name_set("p4-dome");
    mdns_txt_item_t txt[] = {
        {"uid", hostname},
        {"fw", fw_version},
    };
    ESP_RETURN_ON_ERROR(mdns_service_add(NULL, "_http", "_tcp", 80, txt, 2), TAG, "mdns service");
    /* A link-local address arrives without an IP event, so enable and announce explicitly
     * (again on every link up, see link_local_watch_task). */
    s_mdns_on = true;
    mdns_announce();
    ESP_LOGI(TAG, "mDNS: %s.local", hostname);
    return ESP_OK;
}
