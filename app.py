from flask import Flask, render_template, request, jsonify, redirect, url_for, session, flash
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address
from pymongo import MongoClient
import pandas as pd
from datetime import datetime, timezone
from functools import wraps
from flask_bcrypt import Bcrypt
import logging
import os

from block_sender_db import is_sender_blocked, block_sender
from retrain_model import retrain_model
from ml_predictor import predict_fraud_ml


# ---------------------------------------------------
# Logging Setup
# ---------------------------------------------------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s"
)
logger = logging.getLogger("UPIFraudDetection")


# ---------------------------------------------------
# App Configuration
# ---------------------------------------------------
app = Flask(__name__)
app.secret_key = "upi_fraud_detection"

bcrypt = Bcrypt(app)
limiter = Limiter(get_remote_address, app=app)


# ---------------------------------------------------
# MongoDB Setup
# ---------------------------------------------------
client = MongoClient("mongodb://localhost:27017/")
db = client["upi_fraud_db"]
transactions_collection = db["transactions"]
flagged_collection = db["flagged_transactions"]
users_collection = db["users"]


# ---------------------------------------------------
# Constants
# ---------------------------------------------------
BLACKLIST = {"scam@upi", "fraud123@okaxis", "spam@okhdfc"}
NEW_FLAGGED_COUNTER = 0
N_RETRAIN = 500


# ---------------------------------------------------
# Authentication Decorators
# ---------------------------------------------------
def login_required(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if not session.get("logged_in"):
            return redirect(url_for("login"))
        return f(*args, **kwargs)
    return decorated_function


def role_required(required_role):
    def decorator(f):
        @wraps(f)
        def decorated_function(*args, **kwargs):
            username = session.get("username")
            if not username:
                return redirect(url_for("login"))

            user = users_collection.find_one({"username": username})
            if not user or user.get("role") != required_role:
                return redirect(url_for("test_fraud_check"))

            return f(*args, **kwargs)
        return decorated_function
    return decorator


# ---------------------------------------------------
# Chart Data Preparation (FIXED & SAFE)
# ---------------------------------------------------
def prepare_chart_data(df):

    if df.empty:
        return {}

    df.columns = df.columns.str.strip().str.lower()

    # ---------- Ensure Time Column ----------
    if "time" not in df.columns:
        df["time"] = pd.Timestamp.now()
    else:
        df["time"] = pd.to_datetime(df["time"], errors="coerce")

    df["time"] = df["time"].fillna(pd.Timestamp.now())

    # ---------- Ensure Device Column ----------
    if "device" not in df.columns:
        df["device"] = "Unknown"

    # ---------- Ensure Reason Column ----------
    if "fraud_reasons" not in df.columns:
        df["fraud_reasons"] = "Normal Transaction"
    else:
        df["fraud_reasons"] = df["fraud_reasons"].astype(str)

    # ---------- Fraud by Day ----------
    day_counts = df["time"].dt.date.value_counts().sort_index()

    # ---------- Fraud by Hour ----------
    hour_counts = df["time"].dt.hour.value_counts().sort_index()

    # ---------- Fraud by Device ----------
    device_counts = df["device"].value_counts()

    return {
        "day_labels": [str(d) for d in day_counts.index],
        "day_data": day_counts.values.tolist(),
        "hour_labels": [str(h) for h in hour_counts.index],
        "hour_data": hour_counts.values.tolist(),
        "device_labels": device_counts.index.tolist(),
        "device_data": device_counts.values.tolist()
    }


# ---------------------------------------------------
# Routes
# ---------------------------------------------------

@app.route("/signup", methods=["GET", "POST"])
def signup():
    if request.method == "POST":

        username = request.form.get("username")
        password = request.form.get("password")

        if users_collection.find_one({"username": username}):
            flash("Username already exists", "error")
            return render_template("signup.html")

        role = "admin" if users_collection.count_documents({}) == 0 else "user"

        hashed_pw = bcrypt.generate_password_hash(password).decode("utf-8")

        users_collection.insert_one({
            "username": username,
            "password": hashed_pw,
            "role": role
        })

        flash("Account created successfully", "success")
        return redirect(url_for("login"))

    return render_template("signup.html")


@app.route("/login", methods=["GET", "POST"])
def login():

    if request.method == "POST":

        username = request.form.get("username")
        password = request.form.get("password")

        user = users_collection.find_one({"username": username})

        if user and bcrypt.check_password_hash(user["password"], password):
            session["logged_in"] = True
            session["username"] = username
            session["role"] = user.get("role")
            return redirect(url_for("index"))

        return render_template("login.html", error="Invalid credentials")

    return render_template("login.html")


@app.route("/logout")
@login_required
def logout():
    session.clear()
    return redirect(url_for("login"))


# ---------------------------------------------------
# Admin Dashboard
# ---------------------------------------------------
@app.route("/")
@role_required("admin")
def index():

    results = list(flagged_collection.find().sort("checked_at", -1))
    df = pd.DataFrame(results)

    charts = prepare_chart_data(df) if not df.empty else {}

    return render_template("index.html",
                           transactions=results,
                           charts=charts)


# ---------------------------------------------------
# Fraud Detection API
# ---------------------------------------------------
@app.route("/api/check_fraud", methods=["POST"])
@limiter.limit("10/minute")
def check_fraud():

    global NEW_FLAGGED_COUNTER

    data = request.get_json()

    sender = data.get("sender", "").lower()
    receiver = data.get("receiver", "").lower()
    amount = float(data.get("amount", 0))
    device = data.get("device", "Unknown")
    timestamp = data.get("timestamp", datetime.utcnow().isoformat())

    try:
        dt = datetime.fromisoformat(timestamp)
    except:
        return jsonify({"error": "Invalid timestamp"}), 400

    reasons = []

    # -------- ML Prediction --------
    try:
        if predict_fraud_ml(data):
            reasons.append("Detected as fraud by ML model")
    except Exception as e:
        logger.error(f"ML Error: {e}")

    # -------- Rule-Based Checks --------
    if sender in BLACKLIST or receiver in BLACKLIST:
        reasons.append("Blacklisted UPI ID")

    if is_sender_blocked(sender):
        reasons.append("Sender already blocked")

    if amount > 10000:
        reasons.append("High transaction amount")

    if dt.hour < 5:
        reasons.append("Suspicious transaction hour")

    allowed_devices = ["Android", "iOS", "Windows", "Linux"]
    if device not in allowed_devices:
        reasons.append("Unknown device")

    is_fraud = len(reasons) > 0

    # -------- Save Transaction --------
    transaction_record = {
        "sender": sender,
        "receiver": receiver,
        "amount": amount,
        "device": device,
        "time": dt,
        "is_fraud": is_fraud,
        "fraud_reasons": "; ".join(reasons) if reasons else "Legit Transaction",
        "checked_at": datetime.now(timezone.utc)
    }

    flagged_collection.insert_one(transaction_record)

    # -------- Auto Block --------
    if is_fraud and not is_sender_blocked(sender):
        block_sender(sender, reason=transaction_record["fraud_reasons"])

    # -------- Retraining --------
    if is_fraud:
        NEW_FLAGGED_COUNTER += 1

    if NEW_FLAGGED_COUNTER >= N_RETRAIN:
        try:
            retrain_model()
            logger.info("ML Model Retrained")
        except Exception as e:
            logger.error(f"Retrain Error: {e}")
        NEW_FLAGGED_COUNTER = 0

    return jsonify({
        "is_fraud": is_fraud,
        "reasons": reasons if reasons else ["Legit Transaction"]
    })


@app.route("/test-fraud-check")
@login_required
def test_fraud_check():
    return render_template("test_form.html")


# ---------------------------------------------------
# Run App
# ---------------------------------------------------
if __name__ == "__main__":
    logger.info("Starting UPI Fraud Detection App...")
    app.run(debug=True)