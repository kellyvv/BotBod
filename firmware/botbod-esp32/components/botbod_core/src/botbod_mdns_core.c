/*
 * Copyright (c) BotBod Contributors
 * BotBod 零堆分配局域网 mDNS 查询构造与防死循环响应解析核心（RFC 6762 / 6763）
 * SPDX-License-Identifier: Apache-2.0
 */

#include "botbod_core.h"

#include <ctype.h>
#include <stdio.h>
#include <string.h>

static uint16_t rd_be16(const uint8_t *p) {
    return (uint16_t)(((uint16_t)p[0] << 8) | (uint16_t)p[1]);
}

static void wr_be16(uint8_t *p, uint16_t v) {
    p[0] = (uint8_t)((v >> 8) & 0xFFu);
    p[1] = (uint8_t)(v & 0xFFu);
}

static bool ascii_ieq(const char *a, const char *b) {
    if (!a || !b) {
        return false;
    }
    while (*a && *b) {
        if (tolower((unsigned char)*a) != tolower((unsigned char)*b)) {
            return false;
        }
        a++;
        b++;
    }
    return *a == '\0' && *b == '\0';
}

static bool ascii_ends_with_ci(const char *str, const char *suffix) {
    if (!str || !suffix) {
        return false;
    }
    size_t sl = strlen(str);
    size_t fl = strlen(suffix);
    if (sl < fl) {
        return false;
    }
    return ascii_ieq(str + (sl - fl), suffix);
}

/* 编码点分域名到 DNS 标签格式（带严格长度与缓冲区边界校验） */
static size_t encode_dns_name(const char *name, uint8_t *out, size_t cap) {
    if (!name || !out || cap < 2u) {
        return 0u;
    }
    size_t pos = 0u;
    const char *p = name;
    while (*p == '.') {
        p++;
    }
    while (*p) {
        const char *dot = strchr(p, '.');
        size_t lbl_len = dot ? (size_t)(dot - p) : strlen(p);
        if (lbl_len == 0u) {
            if (!dot) {
                break;
            }
            p = dot + 1;
            continue;
        }
        if (lbl_len > 63u || pos + 1u + lbl_len + 1u > cap) {
            return 0u;
        }
        out[pos++] = (uint8_t)lbl_len;
        memcpy(out + pos, p, lbl_len);
        pos += lbl_len;
        if (!dot) {
            break;
        }
        p = dot + 1;
    }
    if (pos == 0u || pos >= cap) {
        return 0u;
    }
    out[pos++] = 0u;
    return pos;
}

/* 带跳数与偏移双保护的 DNS 名称解码器，彻底杜绝压缩指针环与越界读 */
static bool decode_dns_name(const uint8_t *pkt, size_t len, size_t offset,
                            char *out_name, size_t out_cap, size_t *out_next_off) {
    if (!pkt || !out_name || out_cap < 2u || offset >= len) {
        return false;
    }
    size_t cur = offset;
    size_t end_off = 0u;
    bool jumped = false;
    size_t jumps = 0u;
    size_t out_pos = 0u;
    size_t label_cnt = 0u;

    while (cur < len) {
        if (label_cnt > 64u || jumps > 16u) {
            return false;
        }
        uint8_t tag = pkt[cur];
        if (tag == 0u) {
            if (!jumped) {
                end_off = cur + 1u;
            }
            out_name[out_pos] = '\0';
            if (out_next_off) {
                *out_next_off = end_off;
            }
            return true;
        }
        if ((tag & 0xC0u) == 0xC0u) {
            if (cur + 1u >= len) {
                return false;
            }
            size_t ptr = (size_t)(((size_t)(tag & 0x3Fu) << 8) | (size_t)pkt[cur + 1u]);
            if (ptr >= len || ptr == cur) {
                return false;
            }
            if (!jumped) {
                end_off = cur + 2u;
                jumped = true;
            }
            cur = ptr;
            jumps++;
            continue;
        }
        if ((tag & 0xC0u) != 0u) {
            return false;
        }
        size_t lbl_len = (size_t)tag;
        cur++;
        if (cur + lbl_len > len) {
            return false;
        }
        if (out_pos > 0u) {
            if (out_pos + 1u >= out_cap) {
                return false;
            }
            out_name[out_pos++] = '.';
        }
        if (out_pos + lbl_len >= out_cap) {
            return false;
        }
        for (size_t i = 0u; i < lbl_len; ++i) {
            out_name[out_pos++] = (char)tolower((unsigned char)pkt[cur + i]);
        }
        cur += lbl_len;
        label_cnt++;
    }
    return false;
}

size_t botbod_mdns_build_query(const char *qname, uint16_t qtype,
                               uint8_t *out_buf, size_t cap) {
    if (!qname || !out_buf || cap < 24u) {
        return 0u;
    }
    memset(out_buf, 0, 12u);
    /* 标准 mDNS 查询头：ID=0, Flags=0x0000, QDCOUNT=1 */
    wr_be16(out_buf + 4u, 1u);
    size_t name_len = encode_dns_name(qname, out_buf + 12u, cap - 16u);
    if (name_len == 0u) {
        return 0u;
    }
    size_t tail = 12u + name_len;
    if (tail + 4u > cap) {
        return 0u;
    }
    wr_be16(out_buf + tail, qtype);
    wr_be16(out_buf + tail + 2u, 0x0001u); /* CLASS IN */
    return tail + 4u;
}

bool botbod_mdns_format_fallback_url(const char *hostname, uint16_t port,
                                     char *out_url, size_t cap) {
    if (!out_url || cap < 24u) {
        return false;
    }
    const char *host = (hostname && hostname[0]) ? hostname : BOTBOD_MDNS_DEFAULT_HOST;
    uint16_t eff_port = port > 0u ? port : BOTBOD_MDNS_DEFAULT_PORT;
    char raw[BOTBOD_HUB_URL_MAX];
    char norm_host[BOTBOD_HOST_MAX + 1];
    int n = snprintf(raw, sizeof(raw), "http://%s:%u", host, (unsigned)eff_port);
    if (n <= 0 || (size_t)n >= sizeof(raw)) {
        return false;
    }
    return botbod_normalize_hub_url(raw, out_url, cap, norm_host, sizeof(norm_host));
}

bool botbod_mdns_parse_response(const uint8_t *pkt, size_t len,
                                botbod_mdns_result_t *out) {
    if (!pkt || len < 12u || !out) {
        return false;
    }
    memset(out, 0, sizeof(*out));

    uint16_t flags = rd_be16(pkt + 2u);
    /* QR 必须为 1（响应帧） */
    if ((flags & 0x8000u) == 0u) {
        return false;
    }

    uint16_t qdcount = rd_be16(pkt + 4u);
    uint16_t ancount = rd_be16(pkt + 6u);
    uint16_t nscount = rd_be16(pkt + 8u);
    uint16_t arcount = rd_be16(pkt + 10u);
    uint32_t total_rr = (uint32_t)ancount + (uint32_t)nscount + (uint32_t)arcount;
    if (qdcount > 32u || total_rr == 0u || total_rr > 64u) {
        return false;
    }

    size_t off = 12u;
    char scratch_name[BOTBOD_HOST_MAX + 1];

    /* 跳过响应中附带的 Question 段 */
    for (uint16_t i = 0u; i < qdcount; ++i) {
        size_t next_off = 0u;
        if (!decode_dns_name(pkt, len, off, scratch_name, sizeof(scratch_name), &next_off)) {
            return false;
        }
        if (next_off + 4u > len) {
            return false;
        }
        off = next_off + 4u;
    }

    char srv_target[BOTBOD_HOST_MAX + 1] = "";
    uint16_t srv_port = 0u;
    bool has_srv = false;

    char matched_ip[16] = "";
    char fallback_ip[16] = "";
    char fallback_host[BOTBOD_HOST_MAX + 1] = "";

    /* 记录 A 记录候选池，兼容 A 记录出现在 SRV 之前或之后两种报文顺序 */
    char a_hosts[8][BOTBOD_HOST_MAX + 1];
    char a_ips[8][16];
    size_t a_count = 0u;

    for (uint32_t i = 0u; i < total_rr; ++i) {
        size_t next_off = 0u;
        if (!decode_dns_name(pkt, len, off, scratch_name, sizeof(scratch_name), &next_off)) {
            return false;
        }
        if (next_off + 10u > len) {
            return false;
        }
        uint16_t rtype = rd_be16(pkt + next_off);
        uint16_t rclass = rd_be16(pkt + next_off + 2u) & 0x7FFFu;
        uint16_t rdlen = rd_be16(pkt + next_off + 8u);
        size_t rdata_off = next_off + 10u;
        if (rdata_off + rdlen > len) {
            return false;
        }

        if (rclass == 1u && rtype == BOTBOD_MDNS_TYPE_SRV && rdlen >= 7u) {
            if (ascii_ends_with_ci(scratch_name, "_botbod._tcp.local")) {
                uint16_t port = rd_be16(pkt + rdata_off + 4u);
                char target[BOTBOD_HOST_MAX + 1];
                size_t dummy = 0u;
                if (port > 0u &&
                    decode_dns_name(pkt, len, rdata_off + 6u, target, sizeof(target), &dummy)) {
                    srv_port = port;
                    snprintf(srv_target, sizeof(srv_target), "%s", target);
                    has_srv = true;
                }
            }
        } else if (rclass == 1u && rtype == BOTBOD_MDNS_TYPE_A && rdlen == 4u) {
            const uint8_t *ip = pkt + rdata_off;
            /* 过滤 0.0.0.0 未指定地址与组播地址 */
            if (!(ip[0] == 0u && ip[1] == 0u && ip[2] == 0u && ip[3] == 0u) && ip[0] < 224u) {
                char ip_str[16];
                snprintf(ip_str, sizeof(ip_str), "%u.%u.%u.%u",
                         (unsigned)ip[0], (unsigned)ip[1], (unsigned)ip[2], (unsigned)ip[3]);
                if (a_count < 8u) {
                    snprintf(a_hosts[a_count], sizeof(a_hosts[a_count]), "%s", scratch_name);
                    snprintf(a_ips[a_count], sizeof(a_ips[a_count]), "%s", ip_str);
                    a_count++;
                }
                if (ascii_ieq(scratch_name, BOTBOD_MDNS_DEFAULT_HOST) && fallback_ip[0] == '\0') {
                    snprintf(fallback_ip, sizeof(fallback_ip), "%s", ip_str);
                    snprintf(fallback_host, sizeof(fallback_host), "%s", scratch_name);
                }
            }
        }

        off = rdata_off + rdlen;
    }

    if (has_srv && srv_target[0] != '\0') {
        for (size_t i = 0u; i < a_count; ++i) {
            if (ascii_ieq(a_hosts[i], srv_target)) {
                snprintf(matched_ip, sizeof(matched_ip), "%s", a_ips[i]);
                break;
            }
        }
    }

    const char *final_ip = matched_ip[0] ? matched_ip : fallback_ip;
    const char *final_host =
        (has_srv && srv_target[0]) ? srv_target : (fallback_host[0] ? fallback_host : BOTBOD_MDNS_DEFAULT_HOST);
    uint16_t final_port = (has_srv && srv_port > 0u) ? srv_port : BOTBOD_MDNS_DEFAULT_PORT;

    if (final_ip[0] == '\0') {
        return false;
    }

    char raw_url[BOTBOD_HUB_URL_MAX];
    char norm_host[BOTBOD_HOST_MAX + 1];
    snprintf(raw_url, sizeof(raw_url), "http://%s:%u", final_ip, (unsigned)final_port);
    if (!botbod_normalize_hub_url(raw_url, out->hub_url, sizeof(out->hub_url),
                                  norm_host, sizeof(norm_host))) {
        return false;
    }

    out->found = true;
    snprintf(out->ipv4, sizeof(out->ipv4), "%s", final_ip);
    out->port = final_port;
    snprintf(out->hostname, sizeof(out->hostname), "%s", final_host);
    return true;
}
