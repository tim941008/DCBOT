package com.minicloud.host

import java.net.Inet4Address
import java.net.NetworkInterface
import java.util.Collections

data class NetworkAddresses(
    val lanIp: String?,
    val tailscaleIp: String?
)

object NetworkUtils {
    fun getAddresses(): NetworkAddresses {
        var lanIp: String? = null
        var tailscaleIp: String? = null

        try {
            val interfaces = Collections.list(NetworkInterface.getNetworkInterfaces())
            for (ni in interfaces) {
                if (!ni.isUp || ni.isLoopback) continue
                val name = ni.name.lowercase()
                for (addr in Collections.list(ni.inetAddresses)) {
                    if (addr !is Inet4Address || addr.isLoopbackAddress) continue
                    val host = addr.hostAddress ?: continue
                    if (isTailscaleIp(host) || name.startsWith("tun")) {
                        if (isTailscaleIp(host)) {
                            tailscaleIp = host
                        }
                    } else if (isPrivateLanIp(host)) {
                        if (lanIp == null || name.startsWith("wlan") || name.startsWith("eth")) {
                            lanIp = host
                        }
                    }
                }
            }
        } catch (_: Exception) {
        }

        return NetworkAddresses(lanIp = lanIp, tailscaleIp = tailscaleIp)
    }

    private fun isTailscaleIp(ip: String): Boolean {
        val parts = ip.split(".")
        if (parts.size != 4) return false
        val first = parts[0].toIntOrNull() ?: return false
        val second = parts[1].toIntOrNull() ?: return false
        // Tailscale uses CGNAT range 100.64.0.0/10 (100.64.x.x - 100.127.x.x)
        return first == 100 && second in 64..127
    }

    private fun isPrivateLanIp(ip: String): Boolean {
        return ip.startsWith("192.168.") ||
            ip.startsWith("10.") ||
            (ip.startsWith("172.") && (ip.split(".").getOrNull(1)?.toIntOrNull() in 16..31))
    }
}
