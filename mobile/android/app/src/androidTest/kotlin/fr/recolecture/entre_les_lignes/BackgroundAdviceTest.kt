package fr.recolecture.entre_les_lignes

import android.content.Intent
import android.os.SystemClock
import android.provider.Settings
import android.view.accessibility.AccessibilityNodeInfo
import androidx.test.platform.app.InstrumentationRegistry
import com.chaquo.python.Python
import org.json.JSONObject
import org.junit.Assert.*
import org.junit.Assume.assumeTrue
import org.junit.Test

class BackgroundAdviceTest {
    private fun containsText(node: AccessibilityNodeInfo?, text: String): Boolean {
        if (node == null) return false
        if (node.text?.contains(text) == true || node.contentDescription?.contains(text) == true) return true
        return (0 until node.childCount).any { containsText(node.getChild(it), text) }
    }

    @Test fun resultIsSavedWhileAnotherAppIsVisible() {
        val device = InstrumentationRegistry.getInstrumentation()
        val context = device.targetContext
        val vault = ApiKeyVault(context)
        assumeTrue(vault.read().isEmpty() && AdviceService.pending(context) == null)
        val open = context.packageManager.getLaunchIntentForPackage(context.packageName)!!
        val activity = device.startActivitySync(open)
        val engine = LocalEngine.get(context)
        val python = Python.getInstance()
        val fixture = python.builtins.callAttr("dict")
        val script = """
            from agent import Advisor
            from threading import Event
            entered, release = Event(), Event()
            original = Advisor.run
            def controlled(self, job, step):
                entered.set()
                assert release.wait(90)
                return {'message': 'Conseil témoin en arrière-plan', 'recommendations': []}
            Advisor.run = controlled
        """.trimIndent()
        python.builtins.callAttr("exec", script, fixture)
        var id = ""
        try {
            vault.write("sk-cle-factice-du-test-local")
            device.runOnMainSync {
                id = AdviceService.launch(activity, """{"prompt":"Test en arrière-plan"}""").getValue("id")
            }
            assertTrue(fixture.callAttr("__getitem__", "entered").callAttr("wait", 30).toBoolean())
            device.runOnMainSync {
                activity.startActivity(Intent(Settings.ACTION_SETTINGS))
                activity.finish()
            }
            val deadline = SystemClock.elapsedRealtime() + 15000
            while (!activity.isDestroyed && SystemClock.elapsedRealtime() < deadline) SystemClock.sleep(100)
            assertTrue(activity.isDestroyed)
            fixture.callAttr("__getitem__", "release").callAttr("set")
            var status: String? = null
            val finish = SystemClock.elapsedRealtime() + 30000
            while (status != "finished" && SystemClock.elapsedRealtime() < finish) {
                device.runOnMainSync { status = AdviceService.pending(context)?.get("status") }
                SystemClock.sleep(100)
            }
            assertEquals("finished", status)
            val row = JSONObject(engine.callAttr("call", "history/$id", null, "").toString()).getJSONObject("data")
            assertEquals("done", row.getString("status"))
            assertEquals("Conseil témoin en arrière-plan", row.getJSONObject("result").getString("message"))
            device.startActivitySync(open)
            val reopen = SystemClock.elapsedRealtime() + 20000
            while (!containsText(device.uiAutomation.rootInActiveWindow, "Conseil témoin en arrière-plan")
                && SystemClock.elapsedRealtime() < reopen) SystemClock.sleep(200)
            assertTrue(containsText(device.uiAutomation.rootInActiveWindow, "Conseil témoin en arrière-plan"))
        } finally {
            fixture.callAttr("__getitem__", "release").callAttr("set")
            python.builtins.callAttr("exec", "Advisor.run = original", fixture)
            device.runOnMainSync { AdviceService.ack(context, id) }
            vault.clear()
        }
    }
}
