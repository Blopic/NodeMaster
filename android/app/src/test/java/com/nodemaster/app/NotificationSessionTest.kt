package com.nodemaster.app

import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotEquals
import org.junit.Assert.assertTrue
import org.junit.Test

class NotificationSessionTest {
    @Test fun restartedServiceUsesDistinctPendingIntentData() {
        val old = NotificationSession.target(18L)
        val next = NotificationSession.target(19L)
        assertNotEquals(old, next)
        assertFalse(NotificationSession.accepts(old, owner = 19L, active = 19L))
        assertTrue(NotificationSession.accepts(next, owner = 19L, active = 19L))
    }

    @Test fun stoppedServiceOrReplacedInstanceIgnoresLateActions() {
        val previous = NotificationSession.target(18L)
        assertFalse(NotificationSession.accepts(previous, owner = 18L, active = 0L))
        assertFalse(NotificationSession.accepts(previous, owner = 18L, active = 19L))
        assertFalse(NotificationSession.accepts(previous, owner = 0L, active = 18L))
        assertFalse(NotificationSession.accepts(NotificationSession.target(0L), owner = 0L, active = 0L))
        assertFalse(NotificationSession.accepts(null, owner = 18L, active = 18L))
    }
}
