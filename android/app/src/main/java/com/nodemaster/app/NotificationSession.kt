package com.nodemaster.app

/** PendingIntent identity includes Intent.data. A replacement session must get new actions. */
internal object NotificationSession {
    fun target(session: Long) = "nodemaster://service/$session"

    fun accepts(data: String?, owner: Long, active: Long): Boolean =
        owner != 0L && owner == active && data == target(owner)
}
