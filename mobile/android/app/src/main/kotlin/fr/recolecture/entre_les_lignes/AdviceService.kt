package fr.recolecture.entre_les_lignes

import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.app.Service
import android.content.Context
import android.content.Intent
import android.os.Build
import android.os.Handler
import android.os.IBinder
import android.os.Looper
import androidx.core.app.NotificationCompat
import androidx.core.content.ContextCompat
import org.json.JSONObject
import java.util.UUID
import java.util.concurrent.Executors

class AdviceService : Service() {
    companion object {
        private const val CHANNEL = "iris_advice"
        private const val NOTIFICATION = 730
        // Accès sur le thread principal. Seul l'identifiant doit survivre au processus.
        private var activeId: String? = null
        private fun prefs(context: Context) = context.getSharedPreferences(CHANNEL, Context.MODE_PRIVATE)

        fun pending(context: Context): Map<String, String>? {
            val stored = prefs(context)
            val id = stored.getString("id", null) ?: return null
            val error = stored.getString("error", null)
            if (error != null) return mapOf("id" to id, "status" to "error", "error" to error)
            return mapOf("id" to id, "status" to if (activeId == id) "running" else "finished")
        }

        fun ack(context: Context, id: String) {
            val stored = prefs(context)
            if (activeId != id && stored.getString("id", null) == id) stored.edit().clear().apply()
        }

        fun launch(context: Context, body: String): Map<String, String> {
            pending(context)?.let { return it }
            if (ApiKeyVault(context).read().isEmpty()) return mapOf("status" to "needs_key")
            val id = UUID.randomUUID().toString()
            check(prefs(context).edit().putString("id", id).commit())
            activeId = id
            try {
                ContextCompat.startForegroundService(context, Intent(context, AdviceService::class.java)
                    .putExtra("id", id).putExtra("body", body))
            } catch (error: Exception) {
                activeId = null
                ack(context, id)
                throw error
            }
            return mapOf("id" to id, "status" to "running")
        }
    }

    private val worker = Executors.newSingleThreadExecutor()
    private val main = Handler(Looper.getMainLooper())
    override fun onBind(intent: Intent?): IBinder? = null

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        val manager = getSystemService(NotificationManager::class.java)
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
            manager.createNotificationChannel(NotificationChannel(CHANNEL, "Conseils de lecture", NotificationManager.IMPORTANCE_LOW))
        }
        val open = PendingIntent.getActivity(this, 0, Intent(this, MainActivity::class.java)
            .setFlags(Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_ACTIVITY_SINGLE_TOP),
            PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT)
        val notification = NotificationCompat.Builder(this, CHANNEL)
            .setSmallIcon(android.R.drawable.ic_menu_search)
            .setContentTitle("Iris cherche ta prochaine lecture")
            .setContentText("Le résultat sera enregistré dans ton historique.")
            .setContentIntent(open).setOngoing(true).setOnlyAlertOnce(true).build()
        val id = intent?.getStringExtra("id")
        val body = intent?.getStringExtra("body")
        try {
            startForeground(NOTIFICATION, notification)
        } catch (_: IllegalStateException) {
            if (id != null && id == activeId) {
                prefs(this).edit().putString("error", "Android ne peut pas lancer la recherche en arrière-plan pour le moment. Réessaie dans Iris.").apply()
                activeId = null
            }
            stopSelf(startId)
            return START_NOT_STICKY
        }
        if (id == null || body == null || id != activeId) {
            stopSelf(startId)
            return START_NOT_STICKY
        }
        worker.execute {
            val error = try {
                val export = try { JSONObject(MangaExports.read(this)).toString() }
                    catch (_: Exception) { JSONObject().put("error", true).toString() }
                LocalEngine.get(this).callAttr("background_result", id, body, ApiKeyVault(this).read(), export)
                    .toString().ifEmpty { null }
            } catch (_: Exception) { "La recherche a été interrompue. Réessaie depuis Iris." }
            main.post {
                if (activeId == id) {
                    if (error != null) prefs(this).edit().putString("error", error).apply()
                    activeId = null
                }
                stopSelf(startId)
            }
        }
        return START_NOT_STICKY
    }

    override fun onTimeout(startId: Int, fgsType: Int) {
        stopSelf(startId)
    }

    override fun onDestroy() {
        worker.shutdown()
        super.onDestroy()
    }
}
