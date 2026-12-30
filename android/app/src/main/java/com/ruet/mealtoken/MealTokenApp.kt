package com.ruet.mealtoken

import android.app.Application
import com.ruet.mealtoken.bg.NotificationHelper

class MealTokenApp : Application() {
    override fun onCreate() {
        super.onCreate()
        NotificationHelper(this).ensureChannels()
    }
}
