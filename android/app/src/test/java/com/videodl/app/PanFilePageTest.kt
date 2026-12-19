package com.videodl.app

import androidx.compose.ui.state.ToggleableState
import org.json.JSONArray
import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Test

class PanFilePageTest {
    @Test fun progressFailureAndPartialRefresh() {
        val transfers = LinkApplication().transfers
        val ids = (1..1000).map { "offline-$it" }
        val batch = PanBatch(1, "quark", "test", "", "", ids, 0, "active")
        val task = PanTask(ids.last(), "quark", "file", "", "", 100, 10, TaskStatus.RUNNING, "", "", 0, 0, "")
        try {
            for (id in ids) PanEngine.tasks[id] = task.copy(id = id, status = TaskStatus.QUEUED)
            for (speed in listOf(8000000L, 100000L, 0L, 2000000L)) {
                PanEngine.tasks[task.id] = task.copy(speed = speed)
                assertEquals(speed, transfers.stats(batch).speed)
                assertEquals(task.id, panFilePage(batch.tasks(), 19).last().id)
            }
            PanEngine.tasks[task.id] = task.copy(status = TaskStatus.FAILED, error = "EOF")
            assertEquals("EOF", transfers.stats(batch).error)
            assertEquals(false, transfers.stats(batch).needLogin)
            ids.forEach { PanEngine.tasks.remove(it) }
            val empty = transfers.stats(batch)
            assertEquals(true, empty.waitingForList(ids.size, alive = true, loaded = false))
            assertEquals(false, empty.waitingForList(ids.size, alive = true, loaded = true))
            PanEngine.tasks[task.id] = task
            val partial = transfers.stats(batch)
            assertEquals(true, partial.waitingForList(ids.size, alive = true, loaded = false))
            assertEquals(0, partial.forDisplay(ids.size, alive = true, loaded = false, failed = false).active)
            assertEquals(true, partial.forDisplay(ids.size, alive = true, loaded = false, failed = true).listFailed)
            assertEquals(1, partial.forDisplay(ids.size, alive = true, loaded = true, failed = false).active)
        } finally {
            ids.forEach { PanEngine.tasks.remove(it) }
        }
    }

    @Test fun laterPageFailureKeepsPreviewAndExclusions() {
        val folder = PanNode(JSONObject().put("id", "dir").put("isDir", true), 0, null)
        folder.expanded = true
        val files = (1..1000).map { JSONObject().put("id", "$it").put("name", "file$it").put("size", it) }
        folder.children.addAll(files.take(100).map { PanNode(it, 1, folder) })
        folder.children[1].state = ToggleableState.Off
        folder.state = ToggleableState.Indeterminate
        folder.listingFailed()
        assertEquals(listOf(true, 100, ToggleableState.Indeterminate),
            listOf(folder.expanded, folder.children.size, folder.state))
        assertEquals(ToggleableState.Off, folder.children[1].state)
        val outer = PanNode(JSONObject().put("id", "outer").put("isDir", true), 0, null)
        outer.loaded = true
        outer.children.add(folder)
        outer.state = ToggleableState.Indeterminate
        assertEquals(true, folder.loadNote.contains("重试"))
        assertEquals(true, incompleteSelection(listOf(outer))?.contains("重试"))
        folder.loading = true
        assertEquals(true, incompleteSelection(listOf(outer))?.contains("还在读取"))
        folder.loading = false
        val before = folder.children[1]
        assertEquals(false, folder.finishListing(JSONArray(files)))
        assertEquals(before, folder.children[1])
        assertEquals(1000, folder.children.size)
        assertEquals(listOf("2"), folder.children.filter { it.state == ToggleableState.Off }.map { it.id })
        assertEquals(null, incompleteSelection(listOf(outer)))
    }

    @Test fun changedPreviewRequiresNewSelection() {
        val folder = PanNode(JSONObject().put("id", "dir").put("isDir", true), 0, null)
        folder.expanded = true
        folder.listingFailed()
        assertEquals(false, folder.expanded)
        assertEquals(null, incompleteSelection(listOf(folder)))
        folder.children.add(folder.child(JSONObject().put("id", "1").put("name", "old")))
        folder.listingFailed()
        folder.state = ToggleableState.Off
        assertEquals(null, incompleteSelection(listOf(folder)))
        folder.state = ToggleableState.On
        assertEquals(true, folder.finishListing(JSONArray().put(JSONObject().put("id", "1").put("name", "new"))))
        assertEquals("new", folder.children.single().name)
        assertEquals(ToggleableState.Off, folder.children.single().state)
        assertEquals(ToggleableState.Off, folder.state)
    }

    @Test fun pagesKeepOrderAndLastTask() {
        for (n in listOf(0, 3, 100, 101, 200, 201, 1000)) {
            val tasks = (1..n).map { PanTask("$it", "quark", "file$it", "", "", 100, 10, TaskStatus.RUNNING, "", "", 0, 0, "") }
            val pages = (0..(n - 1) / PAN_PAGE_SIZE).map { panFilePage(tasks, it) }
            assertEquals(tasks, pages.flatten())
            if (n > 0) {
                val changed = tasks.dropLast(1) + tasks.last().copy(status = TaskStatus.FAILED)
                assertEquals("$n", panFilePage(changed, 999).last().id)
                assertEquals(TaskStatus.FAILED, panFilePage(changed, 999).last().status)
            }
        }
    }
}
