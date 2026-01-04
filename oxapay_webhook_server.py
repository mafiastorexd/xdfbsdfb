#!/usr/bin/env python3
"""
OxaPay Webhook Server
Handles payment callbacks from OxaPay gateway
Run this separately: python oxapay_webhook_server.py
"""

from flask import Flask, request, jsonify
import hmac
import hashlib
import json
import logging
from datetime import datetime
import pytz
from config import (
    OXAPAY_API_KEY, OXAPAY_AUTO_APPROVE, BOT_TOKEN, ADMIN_ID
)
from telegram import Bot
from telegram import InlineKeyboardButton, InlineKeyboardMarkup
import asyncio
import sys
import os

# Configure logging first
logging.basicConfig(
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    level=logging.INFO
)
logger = logging.getLogger(__name__)

# Add parent directory to path to import bot functions
sys.path.append(os.path.dirname(os.path.abspath(__file__)))

# Import bot data structures and functions
try:
    from account_seller_bot import (
        pending_payments, accounts_for_sale, save_accounts, save_payments,
        find_account_by_id, get_inventory_config, send_user_safe,
        send_purchase_log_to_channel, send_public_log_to_channel
    )
    from config import PAYMENTS_FILE, ACCOUNTS_FILE
except ImportError as e:
    logger.error(f"Error importing from account_seller_bot: {e}")
    # Fallback: define minimal functions
    pending_payments = {}
    accounts_for_sale = {}
    PAYMENTS_FILE = "account_seller_data/payments.json"
    ACCOUNTS_FILE = "account_seller_data/accounts_for_sale.json"
    def save_accounts(): pass
    def save_payments(): pass
    def load_accounts(): pass
    def load_payments(): pass
    def find_account_by_id(account_id): return None, None
    def get_inventory_config(year): return {"name": "Account", "price_usd": 0, "price_inr": 0}
    async def send_user_safe(bot, user_id, text, **kwargs): pass

# Function to reload payments from file
def reload_payments():
    """Reload payments from file to get latest data"""
    try:
        if os.path.exists(PAYMENTS_FILE):
            with open(PAYMENTS_FILE, 'r', encoding='utf-8') as f:
                data = json.load(f)
                if isinstance(data, dict):
                    if 'payments' in data:
                        payments = data.get('payments', {})
                        logger.info(f"✅ Reloaded {len(payments)} payments from file")
                        return payments
                    else:
                        # Direct payments dict
                        logger.info(f"✅ Reloaded {len(data)} payments from file (direct format)")
                        return data
                return {}
        logger.warning("Payments file not found")
        return {}
    except Exception as e:
        logger.error(f"Error reloading payments: {e}")
        return {}

app = Flask(__name__)

def verify_oxapay_webhook_signature(payload: str, signature: str) -> bool:
    """Verify OxaPay webhook signature (if required)"""
    # OxaPay may use IP whitelisting or different signature method
    # Check OxaPay documentation for webhook verification
    # For now, allow if no signature (OxaPay might use IP whitelisting)
    if not signature:
        return True
    
    if not OXAPAY_API_KEY:
        logger.warning("OXAPAY_API_KEY not set, skipping signature verification")
        return True
    
    # If OxaPay uses signature verification, implement based on their docs
    return True

async def process_oxapay_payment(data):
    """Process OxaPay payment webhook"""
    try:
        # RELOAD payments from file first (critical!) - webhook server runs separately
        pending_payments = reload_payments()
        logger.info(f"📥 Reloaded {len(pending_payments)} payments from file")
        
        # Reload accounts from file too
        accounts_for_sale = {}
        try:
            from config import ACCOUNTS_FILE
            if os.path.exists(ACCOUNTS_FILE):
                with open(ACCOUNTS_FILE, 'r', encoding='utf-8') as f:
                    accounts_for_sale = json.load(f)
                logger.info(f"📥 Reloaded accounts from file")
        except Exception as e:
            logger.error(f"Error reloading accounts: {e}")
        
        # OxaPay webhook format
        track_id_raw = data.get('track_id') or data.get('invoiceId') or data.get('trackId')
        order_id = data.get('orderId') or data.get('order_id') or ""
        status = data.get('status')
        amount = data.get('amount')
        currency = data.get('currency')
        
        # Convert track_id to string for comparison (always use string)
        track_id = str(track_id_raw) if track_id_raw else None
        
        logger.info(f"OxaPay webhook received: track_id={track_id}, order_id={order_id}, status={status}")
        logger.info(f"Full webhook data: {data}")
        
        # Find payment by order_id (which is our payment_id) or track_id
        payment = None
        payment_id = None
        
        # First try order_id (most reliable)
        if order_id and order_id.strip():
            if order_id in pending_payments:
                payment_id = order_id
                payment = pending_payments[order_id]
                logger.info(f"✅ Payment found by order_id: {payment_id}")
            else:
                logger.warning(f"⚠️ order_id '{order_id}' not found in pending_payments")
                # Try case-insensitive match
                order_id_upper = order_id.upper()
                for pid in pending_payments.keys():
                    if pid.upper() == order_id_upper:
                        payment_id = pid
                        payment = pending_payments[pid]
                        logger.info(f"✅ Payment found by order_id (case-insensitive): {payment_id}")
                        break
        
        # If not found by order_id, try track_id
        if not payment and track_id:
            logger.info(f"🔍 Searching for payment with track_id: {track_id}")
            for pid, p in pending_payments.items():
                oxapay_id = str(p.get("oxapay_payment_id", "")).strip()
                # Handle None and empty strings
                if oxapay_id and oxapay_id != "None" and oxapay_id != "":
                    logger.info(f"   Checking payment {pid}: oxapay_payment_id='{oxapay_id}'")
                    if oxapay_id == track_id:
                        payment_id = pid
                        payment = p
                        logger.info(f"✅ Payment found by track_id: {payment_id}")
                        break
        
        if not payment:
            logger.error(f"❌ Payment not found for track_id={track_id}, order_id={order_id}")
            logger.info(f"Available payment IDs: {list(pending_payments.keys())}")
            # Log all oxapay_payment_ids for debugging
            for pid, p in pending_payments.items():
                logger.info(f"   Payment {pid}: oxapay_payment_id={p.get('oxapay_payment_id')}, user_id={p.get('user_id')}")
            return
        
        # Update payment status
        if status and status.lower() in ["paid", "completed", "success"]:
            logger.info(f"✅ Payment confirmed! Processing auto-approve for payment_id: {payment_id}")
            
            # Update payment in the reloaded dict
            payment["status"] = "approved"
            payment["oxapay_status"] = status
            
            # Save updated payment to file
            try:
                from config import PAYMENTS_FILE
                if os.path.exists(PAYMENTS_FILE):
                    with open(PAYMENTS_FILE, 'r', encoding='utf-8') as f:
                        file_data = json.load(f)
                    
                    # Update the payment in file data
                    if isinstance(file_data, dict):
                        if 'payments' in file_data:
                            file_data['payments'][payment_id] = payment
                        else:
                            file_data[payment_id] = payment
                    
                    # Save back to file
                    with open(PAYMENTS_FILE, 'w', encoding='utf-8') as f:
                        json.dump(file_data, f, indent=2, ensure_ascii=False)
                    logger.info(f"✅ Payment {payment_id} status updated in file")
            except Exception as e:
                logger.error(f"Error saving payment update: {e}")
                # Fallback to save_payments
                try:
                    save_payments()
                except:
                    pass
            
            # Reset unpaid count when payment is paid
            user_id = payment.get('user_id')
            if user_id:
                user_id_str = str(user_id)
                try:
                    from account_seller_bot import bot_users, add_user, save_users
                    if user_id_str in bot_users:
                        # Reset unpaid count when payment succeeds
                        bot_users[user_id_str]["oxapay_unpaid"] = 0
                        save_users()
                        logger.info(f"OxaPay payment paid for user {user_id_str}, unpaid count reset")
                except Exception as e:
                    logger.error(f"Error updating user unpaid count: {e}")
            
            # Auto-approve if enabled (for account purchases)
            if OXAPAY_AUTO_APPROVE:
                # Mark payment as approved (same as manual approval)
                payment['status'] = 'approved'
                
                # Mark account as sold (same as manual approval)
                account_id = payment.get("account_id")
                year = payment.get("year")
                user_id = payment['user_id']
                
                logger.info(f"Processing auto-approve: account_id={account_id}, year={year}, user_id={user_id}")
                
                # Reload accounts to get latest data
                reload_payments()
                try:
                    if os.path.exists(ACCOUNTS_FILE):
                        with open(ACCOUNTS_FILE, 'r', encoding='utf-8') as f:
                            accounts_for_sale = json.load(f)
                except Exception as e:
                    logger.error(f"Error reloading accounts: {e}")
                
                account = None
                if year and year in accounts_for_sale:
                    for acc in accounts_for_sale[year].get('accounts', []):
                        if acc.get('account_id') == account_id:
                            account = acc
                            break
                
                if account and account.get('status') == 'available':
                    account['status'] = 'sold'
                    account['sold_to'] = user_id
                    account['sold_at'] = datetime.now(pytz.timezone("Asia/Kolkata")).isoformat()
                    
                    # Save account update to file directly (same as manual approval)
                    try:
                        from config import ACCOUNTS_FILE
                        if os.path.exists(ACCOUNTS_FILE):
                            with open(ACCOUNTS_FILE, 'r', encoding='utf-8') as f:
                                accounts_data = json.load(f)
                            
                            # Update account in file data
                            if year in accounts_data and 'accounts' in accounts_data[year]:
                                for idx, acc in enumerate(accounts_data[year]['accounts']):
                                    if acc.get('account_id') == account_id:
                                        accounts_data[year]['accounts'][idx] = account
                                        break
                            
                            # Save back to file
                            with open(ACCOUNTS_FILE, 'w', encoding='utf-8') as f:
                                json.dump(accounts_data, f, indent=2, ensure_ascii=False)
                            logger.info(f"✅ Account {account_id} marked as sold and saved to file")
                            
                            # Also update in-memory data to ensure buttons work
                            if year in accounts_for_sale and 'accounts' in accounts_for_sale[year]:
                                for idx, acc in enumerate(accounts_for_sale[year]['accounts']):
                                    if acc.get('account_id') == account_id:
                                        accounts_for_sale[year]['accounts'][idx] = account
                                        break
                            
                            # Save payment status (same as manual approval)
                            try:
                                save_payments()
                                logger.info(f"✅ Payment marked as approved")
                            except Exception as e:
                                logger.error(f"Error saving payment status: {e}")
                    except Exception as e:
                        logger.error(f"Error saving account update: {e}")
                        # Fallback to save_accounts
                        try:
                            save_accounts()
                            save_payments()
                        except:
                            pass
                    
                    # Send account to user (same as manual approval)
                    inv_config = get_inventory_config(year)
                    account_name = inv_config["name"]
                    phone_number = account.get('account_info', {}).get('phone', 'N/A')
                    login_completed = account.get('login_completed', False)
                    
                    # Setup keyboard based on login status
                    if login_completed:
                        keyboard = InlineKeyboardMarkup([
                            [InlineKeyboardButton("📋 Get Session String", callback_data=f"get_session:{account_id}")]
                        ])
                    else:
                        keyboard = InlineKeyboardMarkup([
                            [InlineKeyboardButton("📱 Check OTP", callback_data=f"check_otp:{account_id}")],
                            [InlineKeyboardButton("📋 Get Session String", callback_data=f"get_session:{account_id}")]
                        ])
                    
                    # Initialize bot properly for async operations
                    bot = Bot(token=BOT_TOKEN)
                    try:
                        await bot.initialize()
                        # Combined Payment Approved + OTP Monitoring message (SHORT & PREMIUM)
                        await send_user_safe(
                            bot,
                            user_id,
                            f"✅ <b>Payment Approved!</b>\n\n"
                            f"━━━━━━━━━━━━━━━━━━\n"
                            f"📱 <code>{account_name}</code>\n"
                            f"📞 <code>{phone_number}</code>\n"
                            f"━━━━━━━━━━━━━━━━━━\n\n"
                            f"🔍 <b>Auto-monitoring OTP...</b>\n"
                            f"✨ We'll notify you when detected!",
                            reply_markup=keyboard,
                            parse_mode="HTML"
                        )
                        logger.info(f"✅ Account {account_id} sent to user {user_id} via OxaPay auto-approve")
                        
                        # NOTE: Logs will be sent automatically when login is completed via monitor_login_success
                        # Same as manual approval - logs only sent after successful login verification
                    finally:
                        await bot.close()
                else:
                    logger.warning(f"⚠️ Account {account_id} not found or already sold")
            else:
                logger.info("Auto-approve is disabled in config")
        
        elif status and status.lower() in ["expired", "cancelled", "failed", "rejected"]:
            payment["status"] = "rejected"
            payment["oxapay_status"] = status
            
            # Track expired/unpaid OxaPay invoice (unpaid count already incremented when invoice was created)
            # Just check if user should be restricted now
            user_id = payment.get('user_id')
            if user_id and status.lower() == "expired":
                user_id_str = str(user_id)
                try:
                    from account_seller_bot import bot_users, add_user, save_users, is_user_restricted
                    if user_id_str not in bot_users:
                        add_user(user_id, None)
                    # Check if user should be restricted (unpaid count already tracked)
                    if is_user_restricted(user_id):
                        logger.warning(f"User {user_id_str} restricted due to expired OxaPay invoices")
                except Exception as e:
                    logger.error(f"Error checking user restriction: {e}")
            
            # Save updated payment to file
            try:
                from config import PAYMENTS_FILE
                if os.path.exists(PAYMENTS_FILE):
                    with open(PAYMENTS_FILE, 'r', encoding='utf-8') as f:
                        file_data = json.load(f)
                    
                    # Update the payment in file data
                    if isinstance(file_data, dict):
                        if 'payments' in file_data:
                            file_data['payments'][payment_id] = payment
                        else:
                            file_data[payment_id] = payment
                    
                    # Save back to file
                    with open(PAYMENTS_FILE, 'w', encoding='utf-8') as f:
                        json.dump(file_data, f, indent=2, ensure_ascii=False)
                    logger.info(f"✅ Payment {payment_id} status updated to rejected in file")
            except Exception as e:
                logger.error(f"Error saving payment update: {e}")
                try:
                    save_payments()
                except:
                    pass
            
            logger.info(f"❌ Payment {payment_id} rejected with status: {status}")
        
    except Exception as e:
        logger.error(f"Error processing OxaPay payment: {e}", exc_info=True)

@app.route('/webhook', methods=['POST'])
def handle_webhook():
    """Handle OxaPay webhook"""
    try:
        # Get raw POST data
        post_data = request.get_data(as_text=True)
        
        # Log incoming webhook for debugging
        logger.info(f"OxaPay webhook received: {post_data}")
        logger.info(f"Headers: {dict(request.headers)}")
        
        # Get signature from headers (if OxaPay uses it)
        signature = request.headers.get('Sign') or request.headers.get('sign') or request.headers.get('X-Signature')
        
        # Verify signature (if provided - OxaPay might use IP whitelisting instead)
        if signature:
            if not verify_oxapay_webhook_signature(post_data, signature):
                logger.warning("Invalid signature in webhook request")
                return jsonify({'error': 'Invalid signature'}), 400
        else:
            logger.info("No signature in webhook (OxaPay might use IP whitelisting)")
        
        # Parse JSON data
        try:
            data = json.loads(post_data)
        except json.JSONDecodeError:
            # Try form data
            data = request.get_json() or request.form.to_dict()
        
        logger.info(f"Parsed webhook data: {data}")
        
        # Process payment asynchronously
        asyncio.run(process_oxapay_payment(data))
        
        return jsonify({'status': 'ok'}), 200
        
    except Exception as e:
        logger.error(f"Error handling OxaPay webhook: {e}", exc_info=True)
        return jsonify({'error': str(e)}), 500

@app.route('/health', methods=['GET'])
def health_check():
    """Health check endpoint"""
    return jsonify({'status': 'ok'}), 200

if __name__ == '__main__':
    logger.info("Starting OxaPay webhook server on port 5000...")
    logger.info(f"Webhook URL should be: http://your-ngrok-url.ngrok.io/webhook")
    logger.info(f"Make sure to update OXAPAY_WEBHOOK_URL in config.py with your ngrok URL")
    app.run(host='0.0.0.0', port=5000, debug=False)

