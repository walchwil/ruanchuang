package com.example.help_stu_agent.data.sync

import org.junit.Assert.*
import org.junit.Test

class RoomMaintenancePolicyTest {
    @Test fun expensiveRebuildRequiresMeaningfulFreePagesAndEnoughTemporarySpace() {
        val mib = 1024L * 1024
        assertTrue(shouldReclaimRoomPages(4096, 8192, 4096, 80 * mib, false))
        assertFalse(shouldReclaimRoomPages(4096, 8192, 4096, 40 * mib, false))
        assertTrue(shouldReclaimRoomPages(4096, 8192, 4096, 40 * mib, true))
        assertFalse(shouldReclaimRoomPages(4096, 8192, 4096, 7 * mib, true))
        assertFalse(shouldReclaimRoomPages(4096, 8192, 1000, 80 * mib, false))
        assertFalse(shouldReclaimRoomPages(4096, 65536, 4096, 800 * mib, false))
        assertFalse(shouldReclaimRoomPages(0, 8192, 4096, 80 * mib, false))
        assertFalse(shouldReclaimRoomPages(4096, 8192, 9000, 80 * mib, false))
        assertFalse(shouldReclaimRoomPages(65536, Long.MAX_VALUE, Long.MAX_VALUE, Long.MAX_VALUE, false))
    }
}
